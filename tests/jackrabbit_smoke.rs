use jackfield::jackrabbit::*;
use std::sync::Arc;

/// A routing table can be exercised without a connector, sockets or background tasks.
struct Immediate;
impl Route for Immediate {
    fn offer(&self, _: Arc<Message>) -> Receipt {
        let (tx, receipt) = Receipt::channel();
        tx.send(Outcome::Admitted).unwrap();
        receipt
    }
}
#[test]
fn reply_log_belongs_to_one_publication_and_its_original_recipients() {
    let mut bus = Bus::default();
    bus.enroll(Peer::new("a", ["ping"]), Immediate);
    let mut p = bus.publish(Message::new("ping", "1", vec![]));
    bus.enroll(Peer::new("b", ["ping"]), Immediate);
    let id = p.id().to_owned();
    let reply = |peer: &str, id: &str| Reply {
        peer: peer.into(),
        message_id: id.into(),
        payload: vec![],
    };
    assert_eq!(p.recipients().collect::<Vec<_>>(), ["a"]);
    assert!(!p.append(reply("b", &id)));
    assert!(!p.append(reply("a", "another-id")));
    assert!(p.append(reply("a", &id)));
    assert!(!p.append(reply("a", &id)));
    assert_eq!(p.replies().len(), 1);
}
