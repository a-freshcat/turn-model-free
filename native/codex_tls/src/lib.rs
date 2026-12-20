use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};
use reqwest::blocking::Client;
use reqwest::header::{HeaderMap, HeaderName, HeaderValue};
use std::time::Duration;

fn client(proxy: Option<&str>, timeout: u64) -> PyResult<Client> {
    let mut builder = Client::builder()
        .use_rustls_tls()
        .no_proxy()
        .pool_max_idle_per_host(4)
        .tcp_keepalive(Duration::from_secs(30))
        .timeout(Duration::from_secs(timeout.max(1)));
    if let Some(proxy) = proxy.filter(|value| !value.is_empty()) {
        builder = builder.proxy(reqwest::Proxy::all(proxy)
            .map_err(|error| PyErr::new::<pyo3::exceptions::PyValueError, _>(error.to_string()))?);
    }
    builder.build().map_err(|error| PyErr::new::<pyo3::exceptions::PyRuntimeError, _>(error.to_string()))
}

fn header_map(value: &Bound<'_, PyDict>) -> PyResult<HeaderMap> {
    let mut result = HeaderMap::new();
    for (key, raw) in value.iter() {
        let key: String = key.extract()?;
        let raw: String = raw.extract()?;
        let name = HeaderName::from_bytes(key.as_bytes())
            .map_err(|error| PyErr::new::<pyo3::exceptions::PyValueError, _>(error.to_string()))?;
        let value = HeaderValue::from_str(&raw)
            .map_err(|error| PyErr::new::<pyo3::exceptions::PyValueError, _>(error.to_string()))?;
        result.append(name, value);
    }
    Ok(result)
}

fn response_tuple(py: Python<'_>, response: reqwest::blocking::Response) -> PyResult<PyObject> {
    let status = response.status().as_u16();
    let headers = PyDict::new(py);
    for (key, value) in response.headers() {
        if let Ok(value) = value.to_str() {
            headers.set_item(key.as_str(), value)?;
        }
    }
    let body = response.bytes().map_err(|error| {
        PyErr::new::<pyo3::exceptions::PyRuntimeError, _>(error.to_string())
    })?;
    let body = PyBytes::new(py, &body);
    Ok((status, headers, body).into_py(py))
}

#[pyfunction]
#[pyo3(signature = (url, headers, body, proxy=None, timeout_sec=60))]
fn post(py: Python<'_>, url: String, headers: &Bound<'_, PyDict>, body: String,
        proxy: Option<String>, timeout_sec: u64) -> PyResult<PyObject> {
    let response = client(proxy.as_deref(), timeout_sec)?
        .post(url)
        .headers(header_map(headers)?)
        .body(body)
        .send()
        .map_err(|error| PyErr::new::<pyo3::exceptions::PyRuntimeError, _>(format!("{error:?}")))?;
    response_tuple(py, response)
}

#[pyfunction]
#[pyo3(signature = (url, headers, proxy=None, timeout_sec=30))]
fn get(py: Python<'_>, url: String, headers: &Bound<'_, PyDict>, proxy: Option<String>,
       timeout_sec: u64) -> PyResult<PyObject> {
    let response = client(proxy.as_deref(), timeout_sec)?
        .get(url)
        .headers(header_map(headers)?)
        .send()
        .map_err(|error| PyErr::new::<pyo3::exceptions::PyRuntimeError, _>(format!("{error:?}")))?;
    response_tuple(py, response)
}

#[pymodule]
fn codex_tls(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(post, module)?)?;
    module.add_function(wrap_pyfunction!(get, module)?)?;
    module.add("transport", "rustls-reqwest")?;
    module.add("rustls_version", "0.23.36")?;
    Ok(())
}
