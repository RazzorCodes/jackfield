"""Subprocess fixture for Python blackbox tests; not a production protocol."""
import base64
import json
import sys

import jackfield

node, state, listen, peers = sys.argv[1:]
mesh = jackfield.Mesh(node, state, listen=listen, topics=["ping"], static_peers=json.loads(peers))
print(json.dumps({"address": mesh.address}), flush=True)
try:
    for line in sys.stdin:
        command = json.loads(line)
        try:
            if command["op"] == "peers":
                result = mesh.peers()
            elif command["op"] == "send":
                payload = base64.b64decode(command["payload"])
                publication = mesh.publish("ping", "v", payload, peer_id=command.get("peer"))
                result = {"id": publication.id, "outcomes": {
                    peer: publication.outcome(peer) for peer in publication.recipients}}
            elif command["op"] == "events":
                result = []
                for event in mesh.drain_events():
                    item = {"kind": event.kind, "peer": event.peer_id, "id": event.message_id}
                    if event.kind == "delivery":
                        item["payload"] = base64.b64encode(event.message.payload).decode()
                        item["incarnation"] = event.message.timestamp[0]
                        event.respond(event.message.id.encode())
                    elif event.kind == "reply":
                        item["payload"] = base64.b64encode(event.payload).decode()
                    result.append(item)
            elif command["op"] == "quit":
                print(json.dumps({"ok": True}), flush=True)
                break
            else:
                raise ValueError("unknown operation")
            print(json.dumps({"ok": result}), flush=True)
        except Exception as exc:
            print(json.dumps({"error": str(exc)}), flush=True)
finally:
    mesh.close()
