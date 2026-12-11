use jackfield::jackrabbit::*;
use std::{sync::Arc, time::Duration};
use tokio::sync::{mpsc, oneshot};
use tokio::time::timeout;

const LIMIT: Duration = Duration::from_secs(2);
type Attempt = (Arc<Message>, oneshot::Sender<Outcome>);
struct Controlled(mpsc::Sender<Attempt>);
impl Connector for Controlled {
    async fn deliver(&mut self, msg: Arc<Message>) -> Outcome {
        let (tx, rx) = oneshot::channel();
        self.0.send((msg, tx)).await.unwrap();
        rx.await.unwrap_or(Outcome::Unknown)
    }
}
fn enroll(bus: &mut Bus, id: &str, kind: &str) -> mpsc::Receiver<Attempt> {
    let (tx, rx) = mpsc::channel(4);
    bus.enroll(Peer::new(id, [kind]), Lane::new(Controlled(tx), 1, LIMIT));
    rx
}
fn msg() -> Message {
    Message::new("change", "v1", vec![42])
}

#[tokio::test]
async fn stalled_lane_does_not_delay_other_recipients_or_acquire_a_second_handoff() {
    timeout(LIMIT, async {
        let mut bus = Bus::default();
        let mut slow = enroll(&mut bus, "slow", "change");
        let mut fast = enroll(&mut bus, "fast", "change");
        let mut other = enroll(&mut bus, "other", "different");
        let mut first = bus.publish(msg());
        let (a, ack) = fast.recv().await.unwrap();
        let (b, stalled) = slow.recv().await.unwrap();
        assert!(Arc::ptr_eq(&a, &b));
        assert_eq!(a.id, first.id());
        assert!(first.outcome("other").await.is_none());
        assert!(other.try_recv().is_err());
        ack.send(Outcome::Admitted).unwrap();
        assert_eq!(first.outcome("fast").await.unwrap(), Outcome::Admitted);
        let mut second = bus.publish(msg());
        fast.recv()
            .await
            .unwrap()
            .1
            .send(Outcome::Admitted)
            .unwrap();
        assert_eq!(second.outcome("fast").await.unwrap(), Outcome::Admitted);
        assert!(slow.try_recv().is_err());
        let mut third = bus.publish(msg());
        assert_eq!(third.outcome("slow").await.unwrap(), Outcome::Full);
        // Same identity, new connector. Old work must not migrate or report success.
        let mut replacement = enroll(&mut bus, "slow", "change");
        assert_eq!(first.outcome("slow").await.unwrap(), Outcome::Unknown);
        assert_eq!(second.outcome("slow").await.unwrap(), Outcome::Offline);
        assert!(stalled.send(Outcome::Admitted).is_err());
        assert!(!bus.retry(&mut first, "slow")); // ambiguous
        assert!(!bus.retry(&mut second, "fast")); // already admitted
        assert!(bus.retry(&mut second, "slow"));
        let (current, ack) = replacement.recv().await.unwrap();
        assert_eq!(current.id, second.id());
        ack.send(Outcome::Admitted).unwrap();
        assert!(bus.leave("slow").unwrap().drain(LIMIT).await);
        assert!(bus.publish(msg()).outcome("slow").await.is_none());
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn deadline_retires_only_the_stalled_connector() {
    let mut bus = Bus::default();
    let (tx, mut rx) = mpsc::channel(1);
    bus.enroll(
        Peer::new("a", ["change"]),
        Lane::new(Controlled(tx), 1, Duration::from_millis(25)),
    );
    let mut first = bus.publish(msg());
    let _hold = timeout(LIMIT, rx.recv()).await.unwrap().unwrap();
    assert_eq!(
        timeout(LIMIT, first.outcome("a")).await.unwrap().unwrap(),
        Outcome::Unknown
    );
    assert_eq!(
        bus.publish(msg()).outcome("a").await.unwrap(),
        Outcome::Offline
    );
}
