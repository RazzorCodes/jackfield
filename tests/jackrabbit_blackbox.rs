//! The test executable doubles as a minimal peer process using the public library.
#![cfg(feature = "jackrabbit-tcp")]
use jackfield::jackrabbit::{
    tcp::{Incoming, open},
    *,
};
use std::{
    env,
    process::{Child, Command},
    time::Duration,
};
use tokio::{
    net::{TcpListener, TcpStream},
    sync::mpsc,
    time::timeout,
};

const LIMIT: Duration = Duration::from_secs(10);
struct Process(Child);
impl Drop for Process {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

#[tokio::test]
#[ignore = "subprocess fixture launched by the fanout scenario"]
async fn process_peer() {
    timeout(LIMIT, async {
        let addr = env::var("JACKRABBIT_FIXTURE_ADDR").unwrap();
        let id = env::var("JACKRABBIT_FIXTURE_ID").unwrap();
        let (tx, mut rx) = mpsc::channel(1);
        let (peer, session) = open(
            TcpStream::connect(addr).await.unwrap(),
            &Peer::new(&id, ["ping"]),
            "origin",
            tx,
            LIMIT,
        )
        .await
        .unwrap();
        let mut bus = Bus::default();
        bus.enroll(peer, Lane::new(session, 1, LIMIT));
        while let Some(Incoming::Delivery { message, .. }) = rx.recv().await {
            if message.payload.is_empty() {
                break;
            }
            let pong = Message::new("pong", &message.etag, message.id.as_bytes().to_vec());
            assert_eq!(
                bus.publish(pong).outcome("origin").await,
                Some(Outcome::Admitted)
            );
        }
    })
    .await
    .unwrap();
}

async fn enroll(
    bus: &mut Bus,
    listener: &TcpListener,
    tx: &mpsc::Sender<Incoming>,
    id: &str,
) -> Process {
    let process = Process(
        Command::new(env::current_exe().unwrap())
            .args(["--exact", "process_peer", "--ignored"])
            .env(
                "JACKRABBIT_FIXTURE_ADDR",
                listener.local_addr().unwrap().to_string(),
            )
            .env("JACKRABBIT_FIXTURE_ID", id)
            .spawn()
            .unwrap(),
    );
    let (peer, session) = open(
        listener.accept().await.unwrap().0,
        &Peer::new("origin", ["pong"]),
        id,
        tx.clone(),
        LIMIT,
    )
    .await
    .unwrap();
    bus.enroll(peer, Lane::new(session, 1, LIMIT));
    process
}

async fn ping(bus: &Bus, inbox: &mut mpsc::Receiver<Incoming>, expected: &[&str]) -> Publication {
    let mut ping = bus.publish(Message::new("ping", "v", vec![1]));
    let mut senders = std::collections::BTreeSet::new();
    for id in expected {
        assert_eq!(ping.outcome(id).await, Some(Outcome::Admitted));
        let Some(Incoming::Delivery { message, from, .. }) = inbox.recv().await else {
            panic!("expected pong")
        };
        assert_eq!(message.payload, ping.id().as_bytes());
        assert!(expected.contains(&from.as_str()) && senders.insert(from));
    }
    ping
}

#[tokio::test]
async fn stopped_peer_does_not_block_fanout_and_can_reenroll() {
    timeout(LIMIT, async {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let mut bus = Bus::default();
        let (tx, mut rx) = mpsc::channel(2);
        let one = enroll(&mut bus, &listener, &tx, "one").await;
        let two = enroll(&mut bus, &listener, &tx, "two").await;
        ping(&bus, &mut rx, &["one", "two"]).await;
        // No subscription to `inventory` is necessary: address the session for `two` only.
        let mut request =
            bus.publish(Message::new("inventory", "1", vec![1]).with_label("peer_id", "two"));
        assert_eq!(request.outcome("two").await, Some(Outcome::Admitted));
        let Some(Incoming::Delivery { from, message, .. }) = rx.recv().await else {
            panic!("missing direct response")
        };
        assert_eq!(from, "two");
        assert_eq!(message.payload, request.id().as_bytes());
        drop(two); // kill process, not a graceful de-enrollment
        let mut interrupted = ping(&bus, &mut rx, &["one"]).await;
        assert!(matches!(
            interrupted.outcome("two").await,
            Some(Outcome::Offline | Outcome::Unknown)
        ));
        let two = enroll(&mut bus, &listener, &tx, "two").await;
        ping(&bus, &mut rx, &["one", "two"]).await;
        bus.publish(Message::new("ping", "end", vec![]));
        for mut child in [one, two] {
            loop {
                if let Some(status) = child.0.try_wait().unwrap() {
                    assert!(status.success());
                    break;
                }
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        }
    })
    .await
    .unwrap();
}
