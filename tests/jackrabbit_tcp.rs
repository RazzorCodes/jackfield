#![cfg(feature = "jackrabbit-tcp")]
use jackfield::jackrabbit::{
    tcp::{Incoming, TcpConnector, open},
    *,
};
use std::time::Duration;
use tokio::{
    net::{TcpListener, TcpStream},
    sync::mpsc,
    time::timeout,
};

const LIMIT: Duration = Duration::from_secs(3);
async fn sockets() -> (TcpStream, TcpStream) {
    let l = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let (a, b) = tokio::join!(TcpStream::connect(l.local_addr().unwrap()), l.accept());
    (a.unwrap(), b.unwrap().0)
}
fn bus((peer, connector): (Peer, TcpConnector)) -> Bus {
    let mut bus = Bus::default();
    bus.enroll(peer, Lane::new(connector, 4, LIMIT));
    bus
}
#[tokio::test]
async fn simultaneous_publications_ack_admission_and_append_late_reply() {
    timeout(LIMIT, async {
        let (a, b) = sockets().await;
        let (at, mut ar) = mpsc::channel(1);
        let (bt, mut br) = mpsc::channel(1);
        let pa = Peer::new("a", ["news"]);
        let pb = Peer::new("b", ["news"]);
        let (a, b) = tokio::join!(open(a, &pa, "b", at, LIMIT), open(b, &pb, "a", bt, LIMIT));
        let (a, b) = (bus(a.unwrap()), bus(b.unwrap()));
        let mut one = a.publish(Message::new("news", "1", vec![12]).with_label("scope", "folder"));
        let directed = Message::new("direct", "2", vec![25]);
        let sent_at = directed.time_sent;
        let mut two = b.publish(directed.with_label("peer_id", "a"));
        assert_eq!(one.outcome("b").await.unwrap(), Outcome::Admitted);
        assert_eq!(two.outcome("a").await.unwrap(), Outcome::Admitted);
        // Remote inbox is full: a socket write alone must not count as success.
        let mut overflow = a.publish(Message::new("news", "3", vec![]));
        assert_eq!(overflow.outcome("b").await.unwrap(), Outcome::Rejected);
        let Some(Incoming::Delivery {
            message,
            respond,
            from,
        }) = br.recv().await
        else {
            panic!("missing delivery")
        };
        assert_eq!(
            (message.id.as_str(), message.etag.as_str(), from.as_str()),
            (one.id(), "1", "a")
        );
        let Some(Incoming::Delivery {
            message: reverse, ..
        }) = ar.recv().await
        else {
            panic!("missing reverse delivery")
        };
        assert_eq!(reverse.id, two.id());
        assert_eq!(reverse.time_sent, sent_at);
        assert_eq!(reverse.label("peer_id"), Some("a"));
        assert_eq!(message.label("peer_id"), None);
        assert_eq!(message.label("scope"), Some("folder"));
        assert_eq!(one.missing_replies().collect::<Vec<_>>(), ["b"]);
        respond.reply(vec![99]).unwrap();
        let Some(Incoming::Reply(reply)) = ar.recv().await else {
            panic!("missing reply")
        };
        assert!(one.append(reply));
        assert_eq!(one.missing_replies().count(), 0);
        assert_eq!(one.replies()["b"], [99]);
        assert_eq!(message.payload, [12]);
    })
    .await
    .unwrap();
}
#[tokio::test]
async fn healthy_idle_sessions_survive_the_silence_limit_and_close_on_eof() {
    let (a, b) = sockets().await;
    let (tx, _rx) = mpsc::channel(1);
    let pa = Peer::new("a", []);
    let pb = Peer::new("b", []);
    let (left, right) = tokio::join!(
        open(a, &pa, "b", tx.clone(), LIMIT),
        open(b, &pb, "a", tx, LIMIT)
    );
    let (_, left) = left.unwrap();
    let (_, right) = right.unwrap();
    assert!(
        timeout(Duration::from_secs(6), left.closed())
            .await
            .is_err()
    );
    drop(right);
    timeout(Duration::from_secs(1), left.closed())
        .await
        .expect("EOF retires the session without waiting five seconds");
}

#[tokio::test]
async fn wrong_peer_id_never_opens_a_route() {
    let (a, b) = sockets().await;
    let (tx, _rx) = mpsc::channel(1);
    let a_id = Peer::new("a", []);
    let b_id = Peer::new("b", []);
    let (a, _) = tokio::join!(
        open(a, &a_id, "not-b", tx.clone(), LIMIT),
        open(b, &b_id, "a", tx, LIMIT)
    );
    assert_eq!(a.err().unwrap().kind(), std::io::ErrorKind::InvalidData);
}
