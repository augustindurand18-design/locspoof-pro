"""LocSpoof Pro — simulation de localisation iOS via le canal développeur Apple."""

from locspoof.backend import DeviceInfo, LocationBackend, LocationBackendError

__version__ = "0.0.1"
__all__ = ["DeviceInfo", "LocationBackend", "LocationBackendError", "__version__"]
