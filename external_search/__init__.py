from .ads import AdsProvider
from .arxiv import ArxivProvider
from .hal import HalProvider
from .zenodo import ZenodoProvider

# Add new providers here: name -> class. Manager and other providers stay untouched.
REGISTRY = {p.name: p for p in (ArxivProvider, ZenodoProvider, HalProvider, AdsProvider)}

"""Independent external search package (no Telegram code)."""
from .base import BaseProvider, Capability
from .errors import (InvalidPdfError, InvalidQueryError, PdfError, PdfTooLargeError,
                     PdfUnavailableError, ProviderError, ProviderNetworkError,
                     ProviderResponseError, ProviderTimeout, SearchFailedError,
                     UnsupportedOperation)
from .factory import build_manager
from .manager import SearchManager
from .models import AccessStatus, SearchField, SearchPage, SearchResult