// Crate root. Re-exports the public API and wires up the optional Python extension module.
pub mod components;
pub mod integrations;
pub mod jackrabbit;

#[cfg(feature = "grpc")]
pub use components::GrpcEndpoint;
#[cfg(feature = "websocket")]
pub use components::WsEndpoint;
pub use components::{
    AffinityRouter, BaseMessage, BlindRouter, Bus, BusCmdHandle, Consumer, DimState, Dimension,
    DispatchEvent, Endpoint, EndpointType, Envelope, EventMeta, JackfieldError, LabelDim, Message,
    Producer, ProducerDim, ProducerHandle, ProducerId, RegistrationBuilder, Router, SizeDim,
    Throttle, Verdict,
};

#[cfg(feature = "python")]
use pyo3::prelude::*;

#[cfg(feature = "python")]
#[pymodule]
fn jackfield(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<integrations::python::PyMesh>()?;
    m.add_class::<integrations::python::PyMessage>()?;
    m.add_class::<integrations::python::PyEvent>()?;
    m.add_class::<integrations::python::PyPublication>()?;
    Ok(())
}
