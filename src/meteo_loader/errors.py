"""Errors shared by providers and archive operations."""


class MeteoLoaderError(RuntimeError):
    """Base error for observation download, parsing or storage."""


class RP5Error(MeteoLoaderError):
    """An rp5 response does not contain a valid observation archive."""


class RP5BatchError(RP5Error):
    """Some stations failed; successful files and the partial report remain."""

    def __init__(self, message, stations):
        super().__init__(message)
        self.stations = stations


class WeaclimError(MeteoLoaderError):
    """The response is not a valid observation table for the requested station."""


class BatchError(MeteoLoaderError):
    """Successful files remain available; stations contains the full report."""

    def __init__(self, message, stations):
        super().__init__(message)
        self.stations = stations
