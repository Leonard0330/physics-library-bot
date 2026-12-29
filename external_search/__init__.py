"""Independent external search package (no Telegram code)."""
from .base import BaseProvider, Capability
from .errors import (InvalidPdfError, InvalidQueryError, PdfError, PdfTooLargeError,
                     PdfUnavailableError, ProviderError, ProviderNetworkError,
                     ProviderResponseError, ProviderTimeout, SearchFailedError,
                     UnsupportedOperation)
from .factory import build_manager
from .manager import SearchManager
from .models import AccessStatus, SearchField, SearchPage, SearchResult
