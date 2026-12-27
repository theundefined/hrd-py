class HRDError(Exception):
    """Base exception for hrd-py"""


class HRDCommunicationError(HRDError):
    """Exception raised for communication errors with HRD API"""


class HRDUncertainResultError(HRDCommunicationError):
    """Raised when a state-changing request (e.g. a paid renewal) was sent but its outcome is
    unknown: HRD may or may not have carried it out, so it must not be blindly repeated"""


class HRDAuthError(HRDError):
    """Exception raised for authentication errors"""


class HRDAPIError(HRDError):
    """Exception raised when the API returns an error message"""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code
