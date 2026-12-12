//! Python bindings for the Jackrabbit mesh. Python polls a bounded event queue;
//! no Python callback runs on a transport, discovery, or Tokio worker thread.
use std::{
    collections::{BTreeMap, HashMap, HashSet, VecDeque},
    future::Future,
    io,
    net::{SocketAddr, TcpListener},
    path::Path,
    pin::Pin,
    sync::{Arc, Mutex},
    time::Duration,
};

use pyo3::{
    exceptions::{PyRuntimeError, PyValueError},
    prelude::*,
    types::PyBytes,
};
use tokio::{runtime::Runtime, time::timeout};
use tokio_stream::StreamExt;

use crate::jackrabbit::{
    AvahiSettings, DiscoveryEvent, Message, Outcome, Peer, PeerClock, Publication, Reply,
    mesh::{Endpoint, Mesh, MeshHandler, MeshSettings, StaticPeer},
    tcp::{Incoming, Responder},
};

const MAX_PAYLOAD: usize = 128 * 1024;
const MAX_EVENTS: usize = 4096;

fn runtime_error(error: impl std::fmt::Display) -> PyErr {
    PyRuntimeError::new_err(error.to_string())
}
fn value_error(error: impl std::fmt::Display) -> PyErr {
    PyValueError::new_err(error.to_string())
}
fn valid_text(text: &str) -> bool {
    !text.is_empty() && text.len() <= 256
}
fn seconds(value: f64) -> PyResult<Duration> {
    Duration::try_from_secs_f64(value).map_err(value_error)
}

#[pyclass(name = "Message", module = "jackfield", frozen)]
pub struct PyMessage {
    inner: Arc<Message>,
}
#[pymethods]
impl PyMessage {
    #[getter]
    fn id(&self) -> &str {
        &self.inner.id
    }
    #[getter]
    fn kind(&self) -> &str {
        &self.inner.kind
    }
    #[getter]
    fn etag(&self) -> &str {
        &self.inner.etag
    }
    #[getter]
    fn labels(&self) -> BTreeMap<String, String> {
        self.inner.labels.clone()
    }
    #[getter]
    fn timestamp(&self) -> (u64, u64) {
        (
            self.inner.time_sent.incarnation,
            self.inner.time_sent.unix_micros,
        )
    }
    #[getter]
    fn payload<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.inner.payload)
    }
}

/// A delivery owns its one optional responder until it is replied to or dropped.
#[pyclass(name = "Event", module = "jackfield")]
pub struct PyEvent {
    #[pyo3(get)]
    kind: String,
    #[pyo3(get)]
    peer_id: Option<String>,
    #[pyo3(get)]
    url: Option<String>,
    #[pyo3(get)]
    detail: Option<String>,
    #[pyo3(get)]
    replaced_alias: Option<String>,
    message: Option<Arc<Message>>,
    response: Option<Responder>,
    reply: Option<Reply>,
}
impl PyEvent {
    fn new(kind: &str, peer_id: Option<String>) -> Self {
        Self {
            kind: kind.into(),
            peer_id,
            url: None,
            detail: None,
            replaced_alias: None,
            message: None,
            response: None,
            reply: None,
        }
    }
}
#[pymethods]
impl PyEvent {
    #[getter]
    fn message(&self) -> Option<PyMessage> {
        self.message.as_ref().map(|inner| PyMessage {
            inner: inner.clone(),
        })
    }
    #[getter]
    fn message_id(&self) -> Option<&str> {
        self.reply
            .as_ref()
            .map(|reply| reply.message_id.as_str())
            .or_else(|| self.message.as_ref().map(|message| message.id.as_str()))
    }
    #[getter]
    fn payload<'py>(&self, py: Python<'py>) -> Option<Bound<'py, PyBytes>> {
        self.reply
            .as_ref()
            .map(|reply| PyBytes::new(py, &reply.payload))
    }
    /// Queue an optional application reply once; this is not a delivery receipt.
    fn respond(&mut self, payload: Vec<u8>) -> PyResult<()> {
        if payload.len() > MAX_PAYLOAD {
            return Err(value_error("payload exceeds 128 KiB"));
        }
        let response = self
            .response
            .take()
            .ok_or_else(|| runtime_error("event has no unused responder"))?;
        response.reply(payload).map_err(runtime_error)
    }
}

struct Events {
    queue: VecDeque<PyEvent>,
    dropped: u64,
    capacity: usize,
}
struct Handler {
    events: Mutex<Events>,
}
impl Handler {
    fn push(&self, event: PyEvent) {
        let mut events = self.events.lock().unwrap();
        if events.queue.len() == events.capacity {
            events.dropped = events.dropped.saturating_add(1);
        } else {
            events.queue.push_back(event);
        }
    }
}
impl MeshHandler for Handler {
    fn registered(&self, id: &str, url: &str, alias: Option<&str>) -> io::Result<()> {
        let mut event = PyEvent::new("registered", Some(id.into()));
        event.url = Some(url.into());
        event.replaced_alias = alias.map(str::to_owned);
        self.push(event);
        Ok(())
    }
    fn disconnected(&self, id: &str) {
        self.push(PyEvent::new("disconnected", Some(id.into())));
    }
    fn enrollment_failed(&self, id: Option<&str>) {
        self.push(PyEvent::new("enrollment_failed", id.map(str::to_owned)));
    }
    fn discovery(&self, event: DiscoveryEvent) {
        let event = match event {
            DiscoveryEvent::Found { peer_id, endpoint } => {
                let mut e = PyEvent::new("discovered", Some(peer_id));
                e.url = Some(endpoint.url());
                e
            }
            DiscoveryEvent::Withdrawn { peer_id, endpoint } => {
                let mut e = PyEvent::new("withdrawn", Some(peer_id));
                e.url = Some(endpoint.url());
                e
            }
            DiscoveryEvent::Unavailable { detail } => {
                let mut e = PyEvent::new("discovery_unavailable", None);
                e.detail = Some(detail);
                e
            }
            DiscoveryEvent::KnownPeerNotFoundYet { peer_id } => {
                PyEvent::new("known_peer_not_found", Some(peer_id))
            }
        };
        self.push(event);
    }
    fn incoming<'a>(
        &'a self,
        _id: &'a str,
        frame: Incoming,
    ) -> Pin<Box<dyn Future<Output = ()> + Send + 'a>> {
        Box::pin(async move {
            match frame {
                Incoming::Delivery {
                    from,
                    message,
                    respond,
                } => {
                    let mut event = PyEvent::new("delivery", Some(from));
                    event.message = Some(message);
                    event.response = Some(respond);
                    self.push(event);
                }
                Incoming::Reply(reply) => {
                    let mut event = PyEvent::new("reply", Some(reply.peer.clone()));
                    event.reply = Some(reply);
                    self.push(event);
                }
            }
        })
    }
}

#[pyclass(name = "Publication", module = "jackfield")]
pub struct PyPublication {
    inner: Publication,
}
#[pymethods]
impl PyPublication {
    #[getter]
    fn id(&self) -> &str {
        self.inner.id()
    }
    #[getter]
    fn recipients(&self) -> Vec<String> {
        self.inner.recipients().map(str::to_owned).collect()
    }
    /// Return None on local wait timeout; Unknown is a distinct transport outcome.
    #[pyo3(signature = (peer_id, timeout_secs=5.0))]
    fn outcome(
        &mut self,
        py: Python<'_>,
        peer_id: String,
        timeout_secs: f64,
    ) -> PyResult<Option<&'static str>> {
        if !self.inner.recipients().any(|id| id == peer_id) {
            return Err(value_error("peer was not a recipient of this publication"));
        }
        let duration = seconds(timeout_secs)?;
        py.allow_threads(|| {
            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_time()
                .build()
                .map_err(runtime_error)?;
            let result =
                runtime.block_on(async { timeout(duration, self.inner.outcome(&peer_id)).await });
            Ok(match result {
                Err(_) => None,
                Ok(Some(Outcome::Admitted)) => Some("admitted"),
                Ok(Some(Outcome::Rejected)) => Some("rejected"),
                Ok(Some(Outcome::Offline)) => Some("offline"),
                Ok(Some(Outcome::Full)) => Some("full"),
                Ok(Some(Outcome::Unknown)) => Some("unknown"),
                Ok(None) => {
                    return Err(value_error("peer was not a recipient of this publication"));
                }
            })
        })
    }
    /// Attach a reply event to this publication; duplicate/unrelated replies return false.
    fn append_reply(&mut self, event: &PyEvent) -> bool {
        event.reply.as_ref().is_some_and(|reply| {
            self.inner.append(Reply {
                peer: reply.peer.clone(),
                message_id: reply.message_id.clone(),
                payload: reply.payload.clone(),
            })
        })
    }
    #[getter]
    fn missing_replies(&self) -> Vec<String> {
        self.inner.missing_replies().map(str::to_owned).collect()
    }
    #[getter]
    fn replies<'py>(&self, py: Python<'py>) -> HashMap<String, Bound<'py, PyBytes>> {
        self.inner
            .replies()
            .iter()
            .map(|(peer, data)| (peer.clone(), PyBytes::new(py, data)))
            .collect()
    }
}

fn parse_endpoint(address: &str) -> PyResult<Endpoint> {
    let (host, port) = address
        .rsplit_once(':')
        .ok_or_else(|| value_error("peer address must be host:port"))?;
    let host = if host.starts_with('[') && host.ends_with(']') {
        &host[1..host.len() - 1]
    } else {
        host
    };
    let port = port.parse::<u16>().map_err(value_error)?;
    if !valid_text(host) || host.contains(['[', ']', '/', ' ', '\t', '\n']) || port == 0 {
        return Err(value_error("invalid peer address"));
    }
    Ok(Endpoint::new(host, port))
}

/// A single independently running Jackrabbit peer; no broker or static peers are required.
#[pyclass(name = "Mesh", module = "jackfield")]
pub struct PyMesh {
    mesh: Option<Arc<Mesh>>,
    runtime: Option<Runtime>,
    handler: Arc<Handler>,
    address: SocketAddr,
}
impl PyMesh {
    fn active(&self) -> PyResult<&Arc<Mesh>> {
        self.mesh
            .as_ref()
            .ok_or_else(|| runtime_error("mesh is closed"))
    }
    fn stop(&mut self) {
        if let Some(mesh) = self.mesh.take() {
            mesh.shutdown();
            mesh.join_discovery();
            if let Some(runtime) = self.runtime.take() {
                runtime.shutdown_timeout(Duration::from_secs(5));
            }
            // Keep a strong reference until Tokio tasks stop so the discovery worker
            // is never joined from its own callback thread.
            drop(mesh);
        }
    }
}
impl Drop for PyMesh {
    fn drop(&mut self) {
        self.stop();
    }
}
#[pymethods]
impl PyMesh {
    #[new]
    #[pyo3(signature = (node_id, state_dir, listen="127.0.0.1:0", topics=None, *, static_peers=None, discovery_service=None, discovery_interface=None, known_ids=None, event_capacity=256, enrollment_kind="jackfield.enroll"))]
    fn new(
        py: Python<'_>,
        node_id: String,
        state_dir: String,
        listen: &str,
        topics: Option<Vec<String>>,
        static_peers: Option<HashMap<String, String>>,
        discovery_service: Option<String>,
        discovery_interface: Option<String>,
        known_ids: Option<Vec<String>>,
        event_capacity: usize,
        enrollment_kind: &str,
    ) -> PyResult<Self> {
        let topics = topics.unwrap_or_default();
        if !valid_text(&node_id)
            || !valid_text(enrollment_kind)
            || topics.len() > 256
            || topics.iter().any(|s| !valid_text(s))
        {
            return Err(value_error("invalid node ID, enrollment kind, or topics"));
        }
        if event_capacity == 0 || event_capacity > MAX_EVENTS {
            return Err(value_error("event_capacity must be between 1 and 4096"));
        }
        if discovery_interface.is_some() && discovery_service.is_none() {
            return Err(value_error(
                "discovery_interface requires discovery_service",
            ));
        }
        if discovery_service.as_ref().is_some_and(|s| !valid_text(s))
            || discovery_interface.as_ref().is_some_and(|s| !valid_text(s))
        {
            return Err(value_error("invalid discovery service or interface"));
        }
        let known: HashSet<_> = known_ids.unwrap_or_default().into_iter().collect();
        if known.iter().any(|id| !valid_text(id) || id == &node_id) {
            return Err(value_error("invalid known peer ID"));
        }
        let statics = static_peers
            .unwrap_or_default()
            .into_iter()
            .map(|(id, address)| {
                if !valid_text(&id) || id == node_id {
                    return Err(value_error("invalid static peer ID"));
                }
                Ok(StaticPeer {
                    id,
                    endpoint: parse_endpoint(&address)?,
                    allow_alias: false,
                })
            })
            .collect::<PyResult<Vec<_>>>()?;
        let addr: SocketAddr = listen.parse().map_err(value_error)?;
        let listener = TcpListener::bind(addr).map_err(runtime_error)?;
        listener.set_nonblocking(true).map_err(runtime_error)?;
        let address = listener.local_addr().map_err(runtime_error)?;
        let clock = py
            .allow_threads(|| PeerClock::open(Path::new(&state_dir)))
            .map_err(runtime_error)?;
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .map_err(runtime_error)?;
        let handler = Arc::new(Handler {
            events: Mutex::new(Events {
                queue: VecDeque::new(),
                dropped: 0,
                capacity: event_capacity,
            }),
        });
        let settings = MeshSettings {
            local: Peer::new(&node_id, topics.iter().map(String::as_str)),
            listen: address,
            enrollment_kind: enrollment_kind.into(),
            static_peers: statics,
            known_ids: known,
            discovery: discovery_service.map(|service| {
                AvahiSettings::new(&service, discovery_interface, Duration::from_secs(60))
            }),
        };
        // Convert the listener before starting discovery: on failure there must
        // not be a discovery callback holding the last mesh reference.
        let listener = {
            let _entered = runtime.enter();
            tokio::net::TcpListener::from_std(listener).map_err(runtime_error)?
        };
        let mesh = Mesh::new(settings, clock, handler.clone()).map_err(runtime_error)?;
        {
            let _entered = runtime.enter();
            let mut streams = mesh.serve(listener);
            let events = handler.clone();
            runtime.spawn(async move {
                while let Some(incoming) = streams.next().await {
                    if let Err(error) = incoming {
                        let mut event = PyEvent::new("listener_error", None);
                        event.detail = Some(error.to_string());
                        events.push(event);
                        break;
                    }
                    // This binding has no HTTP/2 application service.
                }
            });
        }
        Ok(Self {
            mesh: Some(mesh),
            runtime: Some(runtime),
            handler,
            address,
        })
    }
    #[getter]
    fn address(&self) -> String {
        self.address.to_string()
    }
    #[getter]
    fn closed(&self) -> bool {
        self.mesh.is_none()
    }
    fn peers(&self) -> PyResult<HashMap<String, String>> {
        Ok(self.active()?.live_peers())
    }
    fn known_peers(&self) -> PyResult<HashSet<String>> {
        Ok(self.active()?.known_peers())
    }
    /// Cumulative number of events discarded because the bounded queue was full.
    #[getter]
    fn dropped_events(&self) -> u64 {
        self.handler.events.lock().unwrap().dropped
    }
    #[pyo3(signature = (limit=None))]
    fn drain_events(&self, limit: Option<usize>) -> Vec<PyEvent> {
        let mut events = self.handler.events.lock().unwrap();
        let n = limit.unwrap_or(events.queue.len()).min(events.queue.len());
        events.queue.drain(..n).collect()
    }
    /// Offer once to matching peers or an exact peer_id. No automatic retry.
    #[pyo3(signature = (kind, etag, payload, *, peer_id=None, labels=None))]
    fn publish(
        &self,
        kind: &str,
        etag: &str,
        payload: Vec<u8>,
        peer_id: Option<String>,
        labels: Option<BTreeMap<String, String>>,
    ) -> PyResult<PyPublication> {
        let mut labels = labels.unwrap_or_default();
        if let Some(id) = peer_id {
            if labels.contains_key("peer_id") {
                return Err(value_error("peer_id supplied twice"));
            }
            labels.insert("peer_id".into(), id);
        }
        if !valid_text(kind)
            || !valid_text(etag)
            || payload.len() > MAX_PAYLOAD
            || labels.len() > 64
            || labels
                .iter()
                .any(|(k, v)| !valid_text(k) || v.len() > 256 || (k == "peer_id" && !valid_text(v)))
        {
            return Err(value_error(
                "invalid message fields or payload exceeds 128 KiB",
            ));
        }
        let mesh = self.active()?;
        let mut message = mesh.message(kind, etag, payload);
        message.labels = labels;
        Ok(PyPublication {
            inner: mesh.publish(message),
        })
    }
    fn close(&mut self, py: Python<'_>) {
        py.allow_threads(|| self.stop());
    }
    fn __enter__(slf: PyRef<'_, Self>) -> PyResult<PyRef<'_, Self>> {
        slf.active()?;
        Ok(slf)
    }
    fn __exit__(
        &mut self,
        py: Python<'_>,
        _ty: &Bound<'_, PyAny>,
        _value: &Bound<'_, PyAny>,
        _traceback: &Bound<'_, PyAny>,
    ) {
        self.close(py);
    }
}
