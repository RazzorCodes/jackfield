use jackfield::jackrabbit::*;
use std::{cell::RefCell, sync::Arc};

#[test]
fn peer_timestamps_order_across_restart_without_touching_the_etag() {
    let dir = tempfile::tempdir().unwrap();
    let open = || PeerClock::open(dir.path());
    let clock = open().unwrap();
    assert!(open().is_err(), "only one writer per peer clock");
    let first = clock.message("update", "same", vec![]);
    let second = clock.message("update", "same", vec![]);
    assert_eq!(first.etag, second.etag);
    assert!(second.time_sent > first.time_sent);
    drop(clock);
    let restarted = open().unwrap().now();
    // Even a backwards wall clock cannot regress across an incarnation change.
    assert!(
        restarted
            > Timestamp {
                unix_micros: u64::MAX,
                ..second.time_sent
            }
    );
}

struct Tap<'a>(&'a RefCell<Vec<Arc<Message>>>, Outcome);
impl Route for Tap<'_> {
    fn offer(&self, message: Arc<Message>) -> Receipt {
        self.0.borrow_mut().push(message);
        let (tx, receipt) = Receipt::channel();
        tx.send(self.1).unwrap();
        receipt
    }
}

#[tokio::test]
async fn only_the_addressee_receives_a_replay_after_lost_receipt() {
    let target = RefCell::new(Vec::new());
    let bystander = RefCell::new(Vec::new());
    let mut bus = Bus::default();
    bus.enroll(
        Peer::new("other", ["pack"]),
        Tap(&bystander, Outcome::Admitted),
    );
    let mut pack = bus.publish(Message::new("pack", "v", vec![1]).with_label("peer_id", "target"));
    assert_eq!(pack.outcome("target").await, Some(Outcome::Offline));
    bus.enroll(Peer::new("target", []), Tap(&target, Outcome::Unknown));
    assert!(bus.retry(&mut pack, "target"));
    assert_eq!(pack.outcome("target").await, Some(Outcome::Unknown));
    bus.enroll(Peer::new("target", []), Tap(&target, Outcome::Admitted));
    assert!(!bus.retry(&mut pack, "other"));
    assert!(bus.retry(&mut pack, "target"));
    assert_eq!(pack.outcome("target").await, Some(Outcome::Admitted));
    assert!(!bus.retry(&mut pack, "target"));
    let seen = target.borrow();
    assert_eq!(seen.len(), 2);
    assert!(
        Arc::ptr_eq(&seen[0], &seen[1]),
        "same immutable ID, timestamp, ETag and payload"
    );
    assert!(bystander.borrow().is_empty());
}
