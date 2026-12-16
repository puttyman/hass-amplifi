"""The Amplifi coordinator."""
import asyncio
import logging
import aiohttp

from aiohttp.client_exceptions import ClientConnectorError
from datetime import timedelta

from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN
from .client import AmplifiClient, AmplifiClientError

_LOGGER = logging.getLogger(__name__)

WIFI_DEVICES_IDX = 1
DEVICES_INFO_IDX = 2
ETHERNET_PORT_TO_DEVICE_IDX = 3
ETHERNET_PORTS_IDX = 4


class AmplifiDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching Amplifi data from router."""

    def __init__(self, hass, config_entry, hostname, password):
        """Initialize."""
        self._hostname = hostname
        self._password = password
        self._wifi_devices = {}
        self._ethernet_ports = {}
        self._ethernet_devices = {}
        self._wan_speeds = {"download": 0, "upload": 0}
        self._router_mac_addr = None
        self._wan_speeds_available = False
        self._logged_no_router = False
        # Create jar for storing session cookies
        self._jar = aiohttp.CookieJar(unsafe=True)
        # Amplifi uses session cookie so we need a we client with a cookie jar
        self._client_sesssion = async_create_clientsession(
            hass, verify_ssl=False, cookie_jar=self._jar
        )
        self._client = AmplifiClient(
            self._client_sesssion, self._hostname, self._password
        )

        # TODO: Make this a configurable value
        update_interval = timedelta(seconds=10)
        _LOGGER.debug("Data will be update every %s", update_interval)

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=update_interval,
        )
        super().async_add_listener(self.extract_wifi_devices)
        super().async_add_listener(self.extract_ethernet_ports)
        super().async_add_listener(self.extract_ethernet_devices)
        super().async_add_listener(self.extract_wan_speeds)

    async def _async_update_data(self):
        """Update data via library."""
        # The router sometimes drops a single request. Retry once before
        # failing, so one bad poll doesn't make every tracker unavailable.
        for attempt in (1, 2):
            try:
                async with asyncio.timeout(10):
                    return await self._client.async_get_devices()
            except (AmplifiClientError, ClientConnectorError, TimeoutError) as error:
                if attempt == 2:
                    raise UpdateFailed(
                        f"{type(error).__name__}: {error}"
                    ) from error
                _LOGGER.debug(
                    "Fetching data failed (%s: %s), retrying once",
                    type(error).__name__,
                    error,
                )
                await asyncio.sleep(1)

    def extract_wifi_devices(self):
        """Extract wifi devices from raw response after a successful update."""
        if self.data is None:
            return
        wifi_devices = {}
        raw_wifi_devices = self.data[WIFI_DEVICES_IDX]
        if raw_wifi_devices:
            for access_point in raw_wifi_devices:
                for wifi_band in raw_wifi_devices[access_point]:
                    for network_type in raw_wifi_devices[access_point][wifi_band]:
                        for macAddr in raw_wifi_devices[access_point][wifi_band][
                            network_type
                        ]:
                            device_info = raw_wifi_devices[access_point][wifi_band][
                                network_type
                            ][macAddr]
                            device_info["connected_to"] = access_point
                            wifi_devices[macAddr] = device_info

        self._wifi_devices = wifi_devices

    def extract_ethernet_ports(self):
        if self.data is None:
            return
        router_mac_addr = self.get_router_mac_addr()

        # In access point / bridge mode there may be no "Router" node in the
        # topology, and no port data at all. Report no ports instead of failing.
        self._ethernet_ports = (self.data[ETHERNET_PORTS_IDX] or {}).get(
            router_mac_addr, {}
        )
        _LOGGER.debug(f"ports={self.ethernet_ports}")

    def extract_ethernet_devices(self):
        """Try get additional device info for connected ethernet ports."""
        if self.data is None:
            return
        router_mac_addr = self.get_router_mac_addr()

        if router_mac_addr in self.data[ETHERNET_PORT_TO_DEVICE_IDX]:
            ethernet_devices = {}
            raw_devices_info = self.data[DEVICES_INFO_IDX]
            raw_device_to_eth_index = self.data[ETHERNET_PORT_TO_DEVICE_IDX][router_mac_addr]
    
            if raw_device_to_eth_index and raw_devices_info:
                    for device in raw_device_to_eth_index:
                        device_info = raw_devices_info[device]
                        port = raw_device_to_eth_index[device]
                        device_info["connected_to_port"] = port
                        ethernet_devices[device] = device_info
    
            self._ethernet_devices = ethernet_devices
    
            _LOGGER.debug(f"ethernet_devices={self._ethernet_devices}")
        else:
            _LOGGER.debug(f"No ethernet devices found")
            return

    def extract_wan_speeds(self):
        if self.data is None:
            return
        router_mac_addr = self.get_router_mac_addr()

        wan_port_data = (
            (self.data[ETHERNET_PORTS_IDX] or {}).get(router_mac_addr, {}).get("eth-0")
        )
        self._wan_speeds_available = wan_port_data is not None
        if wan_port_data is None:
            return
        if "rx_bitrate" in wan_port_data:
            self._wan_speeds["download"] = wan_port_data["rx_bitrate"] / 1024
        if "tx_bitrate" in wan_port_data:
            self._wan_speeds["upload"] = wan_port_data["tx_bitrate"] / 1024

        _LOGGER.debug(f"wan_speeds={self._wan_speeds}")

    def find_router_mac_in_topology(self, topology_data):
        for k, v in topology_data.items():
            if k == "role" and v == "Router" and "mac" in topology_data:
                self._router_mac_addr = topology_data["mac"]
            elif isinstance(v, dict):
                self.find_router_mac_in_topology(v)
                

    def get_router_mac_addr(self):
        if self._router_mac_addr is None:
            self.find_router_mac_in_topology(self.data[0])

            if self._router_mac_addr is None and not self._logged_no_router:
                self._logged_no_router = True
                _LOGGER.info(
                    "No node with role 'Router' in the AmpliFi topology (is it "
                    "running as an access point or bridge?). Wi-Fi device "
                    "trackers still work; Ethernet port trackers and WAN speed "
                    "sensors are not created"
                )

        return self._router_mac_addr

    @property
    def wifi_devices(self):
        """Return the wifi devices."""
        return self._wifi_devices

    @property
    def ethernet_ports(self):
        """Return the ethernet ports."""
        return self._ethernet_ports
    
    @property
    def ethernet_devices(self):
        """Return the ethernet devices."""
        return self._ethernet_devices

    @property
    def wan_speeds(self):
        """Return the wan speeds."""
        return self._wan_speeds

    @property
    def wan_speeds_available(self):
        """Return whether the router reported WAN port data on the last poll."""
        return self._wan_speeds_available
