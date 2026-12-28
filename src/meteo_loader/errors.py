"""Errors shared by providers and archive operations."""


class MeteoLoaderError(RuntimeError):
    """Base exception for observation download, parsing and storage errors."""


class RP5Error(MeteoLoaderError):
    """Indicate invalid RP5 archive content or station metadata."""


class RP5BatchError(RP5Error):
    """Report RP5 station failures together with partial results.

    Parameters
    ----------
    message : str
        Summary of the batch failure.
    stations : pandas.DataFrame
        Available station results, including successful and failed rows.

    Attributes
    ----------
    stations : pandas.DataFrame
        Station report supplied by the operation; successful files remain
        available.
    """

    def __init__(self, message, stations):
        super().__init__(message)
        self.stations = stations


class WeaclimError(MeteoLoaderError):
    """Indicate an invalid PIK UTC observation page or native table."""


class BatchError(MeteoLoaderError):
    """Report archive-operation failures together with partial results.

    Parameters
    ----------
    message : str
        Summary of the batch failure.
    stations : pandas.DataFrame
        Combined or provider-specific station results.

    Attributes
    ----------
    stations : pandas.DataFrame
        Available station report, including successful rows. Previously
        published valid files are retained.
    """

    def __init__(self, message, stations):
        super().__init__(message)
        self.stations = stations
