"""Streaming helpers for paginated list endpoints."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable, Generator, Generic, Iterator, TypeVar

from ab.api.models.shared import PaginatedList

T = TypeVar("T")


def paginate(
    list_fn: Callable[..., PaginatedList[T]],
    **kwargs: Any,
) -> Generator[PaginatedList[T], None, None]:
    """Yield successive pages from a paginated list endpoint.

    Args:
        list_fn: A bound list method (e.g. ``api.catalog.list``).
        **kwargs: Filter and pagination keyword arguments forwarded to
            *list_fn*.  ``page_number`` is managed automatically and
            should not be passed.

    Yields:
        Each :class:`PaginatedList` page in order until the last page.

    Example::

        from ab import ABConnectAPI, paginate

        api = ABConnectAPI()
        for page in paginate(api.catalog.list, page_size=10):
            for item in page.items:
                print(item.title)
    """
    page_number = kwargs.pop("page_number", 1)
    while True:
        result = list_fn(page_number=page_number, **kwargs)
        if result is None:
            return
        yield result
        if not result.has_next_page:
            return
        page_number += 1


class PaginationMixin(ABC, Generic[T]):
    """Bounded iteration over an endpoint's existing list filters and typed results."""

    @abstractmethod
    def list(self, **kwargs: Any) -> PaginatedList[T]:
        """Return a single page with endpoint-specific filters."""

    def iter_pages(
        self, *, page_size: int = 100, page_number: int = 1, max_pages: int = 10_000, **filters: Any,
    ) -> Iterator[PaginatedList[T]]:
        """Yield pages lazily. Raise RuntimeError if more pages remain at the safety limit."""
        for name, value in (("page_size", page_size), ("page_number", page_number), ("max_pages", max_pages)):
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        pages = paginate(self.list, page_size=page_size, page_number=page_number, **filters)
        for count, page in enumerate(pages, start=1):
            yield page
            if count == max_pages and page.has_next_page:
                raise RuntimeError(f"Pagination reached max_pages={max_pages} with more pages available")

    def iter_all(
        self, *, page_size: int = 100, page_number: int = 1, max_pages: int = 10_000, **filters: Any,
    ) -> Iterator[T]:
        """Yield individual items in page order, using the same guard as iter_pages."""
        for page in self.iter_pages(page_size=page_size, page_number=page_number, max_pages=max_pages, **filters):
            yield from page.items
