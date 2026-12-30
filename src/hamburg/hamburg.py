"""Asynchronous Python client providing Urban Data information of Hamburg."""

from __future__ import annotations

import asyncio
import socket
from dataclasses import dataclass
from http import HTTPStatus
from importlib import metadata
from typing import TYPE_CHECKING, Any, Self

from aiohttp import ClientError, ClientResponseError, ClientSession
from aiohttp.hdrs import METH_GET
from defusedxml import ElementTree
from yarl import URL

from .exceptions import UDPHamburgConnectionError, UDPHamburgError
from .models import Collection, DisabledParking, Garage, ParkAndRide

if TYPE_CHECKING:
    from collections.abc import Callable

VERSION = metadata.version("hamburg")
PR_URL = "https://geodienste.hamburg.de/HH_WFS_P_und_R"
PR_QUERY = {
    "service": "WFS",
    "version": "2.0.0",
    "request": "GetFeature",
    "typeNames": "de.hh.up:p_und_r",
}


class _ServiceUnavailableError(UDPHamburgConnectionError):
    """The service returned HTTP 503."""


@dataclass
class UDPHamburg:
    """Main class for handling data fetching from Urban Data Platform of Hamburg."""

    request_timeout: float = 10.0
    session: ClientSession | None = None

    _close_session: bool = False

    async def _request(
        self,
        uri: str,
        *,
        method: str = METH_GET,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Handle a request to the Urban Data Platform API of Hamburg.

        Args:
        ----
            uri: Request URI, without '/', for example, 'status'
            method: HTTP method to use, for example, 'GET'
            params: Extra options to improve or limit the response.

        Returns:
        -------
            A Python dictionary (text) with the response from
            the Urban Data Platform API.

        Raises:
        ------
            UDPHamburgConnectionError: Timeout occurred while
                connecting to the Urban Data Platform API.
            UDPHamburgError: If the data is not valid.

        """
        url = URL.build(
            scheme="https",
            host="api.hamburg.de",
            path="/datasets/v1/",
        ).join(URL(uri))

        hits = (
            uri == PR_URL and params is not None and params.get("resultType") == "hits"
        )
        headers = {
            "Accept": "application/gml+xml" if hits else "application/geo+json",
            "User-Agent": f"PythonUDPHamburg/{VERSION}",
        }

        if self.session is None:
            self.session = ClientSession()
            self._close_session = True

        try:
            async with asyncio.timeout(self.request_timeout):
                response = await self.session.request(
                    method,
                    url,
                    params=params,
                    headers=headers,
                    ssl=True,
                )
                response.raise_for_status()
        except TimeoutError as exception:
            msg = "Timeout occurred while connecting to the Urban Data Platform API."
            raise UDPHamburgConnectionError(
                msg,
            ) from exception
        except (ClientError, socket.gaierror) as exception:
            msg = "Error occurred while communicating with Urban Data Platform API."
            if (
                isinstance(exception, ClientResponseError)
                and exception.status == HTTPStatus.SERVICE_UNAVAILABLE
            ):
                raise _ServiceUnavailableError(msg) from exception
            raise UDPHamburgConnectionError(msg) from exception

        if hits:
            try:
                root = ElementTree.fromstring(await response.read(), forbid_dtd=True)
                return int(root.attrib["numberMatched"])
            except (ElementTree.ParseError, KeyError, ValueError) as error:
                msg = "Invalid P+R source count"
                raise UDPHamburgError(msg) from error

        content_type = response.headers.get("Content-Type", "")
        if "application/geo+json" not in content_type:
            text = await response.text()
            msg = "Unexpected content type response from the Urban Data Platform API"
            raise UDPHamburgError(
                msg,
                {"Content-Type": content_type, "Response": text},
            )

        return await response.json()

    async def disabled_parkings(
        self,
        limit: int = 10,
    ) -> list[DisabledParking]:
        """Get all disabled parking spaces.

        Args:
        ----
            limit: Number of items to return.

        Returns:
        -------
            A list of DisabledParking objects.

        """
        locations = await self._request(
            "behindertenstellplaetze/collections/behindertenstellplaetze/items",
            params={"limit": limit},
        )
        return [DisabledParking.from_dict(item) for item in locations["features"]]

    async def park_and_rides(
        self,
        limit: int = 10,
    ) -> list[ParkAndRide]:
        """Get all park and ride spaces.

        Args:
        ----
            limit: Number of items to return.

        Returns:
        -------
            A list of ParkAndRide objects.

        """
        try:
            data = await self._request(
                "p_und_r/collections/p_und_r/items", params={"limit": limit}
            )
        except _ServiceUnavailableError:
            return await self._wfs_park_and_rides(limit)
        return [ParkAndRide.from_dict(item) for item in data["features"]]

    async def _wfs_park_and_rides(self, limit: int) -> list[ParkAndRide]:
        """Read a bounded WGS84 GeoJSON selection from the municipal WFS."""
        data = await self._request(
            PR_URL,
            params={
                **PR_QUERY,
                "outputFormat": "application/geo+json",
                "srsName": "EPSG:4326",
                "count": limit,
            },
        )
        features = data.get("features")
        if not isinstance(features, list) or len(features) > limit:
            msg = "Invalid P+R feature collection"
            raise UDPHamburgError(msg)
        ids: set[str] = set()
        for row in features:
            _check_id(row, ids)
        return [ParkAndRide.from_dict(item) for item in features]

    async def park_and_ride_collection(
        self, *, max_records: int = 10000
    ) -> Collection[ParkAndRide]:
        """Restart the full P+R selection via WFS only on HTTP 503."""
        try:
            return await self._collection(
                "p_und_r/collections/p_und_r/items",
                ParkAndRide.from_dict,
                max_records=max_records,
            )
        except _ServiceUnavailableError:
            pass

        count = await self._request(PR_URL, params={**PR_QUERY, "resultType": "hits"})
        if not 0 < count <= max_records:
            msg = "Invalid P+R source count"
            raise UDPHamburgError(msg)
        records = await self._wfs_park_and_rides(max_records)
        if len(records) != count:
            msg = "Incomplete P+R collection"
            raise UDPHamburgError(msg)
        return Collection(records, count, 1, complete=True)

    async def disabled_parking_collection(
        self, *, max_records: int = 10000
    ) -> Collection[DisabledParking]:
        """Retrieve all disabled-parking records with pagination evidence."""
        return await self._collection(
            "behindertenstellplaetze/collections/behindertenstellplaetze/items",
            DisabledParking.from_dict,
            max_records=max_records,
        )

    async def _collection[T](
        self,
        uri: str,
        parse_record: Callable[[dict[str, Any]], T],
        *,
        max_records: int,
    ) -> Collection[T]:
        """Validate count-qualified GeoJSON pages and source IDs."""
        if type(max_records) is not int or max_records < 1:
            msg = "max_records must be positive"
            raise ValueError(msg)
        records: list[T] = []
        identifiers: set[str] = set()
        total: int | None = None
        pages = 0
        while True:
            data = await self._request(
                uri,
                params={"limit": min(1000, max_records), "offset": len(records)},
            )
            count = data.get("numberMatched")
            features = data.get("features")
            if (
                type(count) is not int
                or not 0 <= count <= max_records
                or not isinstance(features, list)
                or type(data.get("numberReturned")) is not int
                or data["numberReturned"] != len(features)
                or (total is not None and count != total)
            ):
                msg = "Invalid or changed source collection count"
                raise UDPHamburgError(msg)
            total = count
            pages += 1
            for feature in features:
                _check_id(feature, identifiers)
                records.append(parse_record(feature))
            if len(records) == total:
                return Collection(records, total, pages, complete=True)
            if not features or len(records) > total:
                msg = "Incomplete source collection"
                raise UDPHamburgError(msg)

    async def garages(
        self,
        limit: int = 10,
        set_filter: str | None = None,
    ) -> list[Garage]:
        """Get all garages.

        Args:
        ----
            limit: Number of items to return.
            set_filter: Filter the garages by a defined filter expression.

        Returns:
        -------
            A list of Garage objects.

        """
        params: dict[str, Any] = {"limit": limit}

        if set_filter is not None:
            params["filter"] = str(set_filter)

        locations = await self._request(
            "parkhaeuser/collections/verkehr_parkhaeuser/items",
            params=params,
        )

        # By default filter out garages without location coordinates.
        return [
            Garage.from_dict(item)
            for item in locations["features"]
            if item["geometry"] is not None
        ]

    async def close(self) -> None:
        """Close open client session."""
        if self.session and self._close_session:
            await self.session.close()

    async def __aenter__(self) -> Self:
        """Async enter.

        Returns
        -------
            The Urban Data Platform object.

        """
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        """Async exit.

        Args:
        ----
            _exc_info: Exec type.

        """
        await self.close()


def _check_id(feature: dict[str, Any], seen: set[str]) -> None:
    """Reject missing and duplicate source identifiers before parsing."""
    identifier = feature.get("id")
    if (
        isinstance(identifier, bool)
        or not isinstance(identifier, (str, int))
        or not str(identifier).strip()
        or str(identifier) in seen
    ):
        msg = "Missing or duplicate source ID"
        raise UDPHamburgError(msg)
    seen.add(str(identifier))
