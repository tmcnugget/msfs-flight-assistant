"""MSFS 2024 SimConnect facility-data access.

Airport taxiway/stand data and enroute waypoint fixes are requested from the
simulator's own facility database. This avoids depending on public map-editing
coverage for the airport movement network.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import math
import struct
import threading
import time


# SIMCONNECT_RECV_ID values are ordinal in the Microsoft SDK enumeration.
RECV_FACILITY_DATA = 28
RECV_FACILITY_DATA_END = 29
RECV_FACILITY_MINIMAL_LIST = 30
# Highest message ID that Python-SimConnect knows about. Anything above this
# makes its callback raise ValueError, so newer messages are not forwarded.
LAST_LIBRARY_RECV_ID = 26

TAXI_PATH_PARKING = 3

# SIMCONNECT_FACILITY_DATA_TYPE values.
FACILITY_AIRPORT = 0
FACILITY_RUNWAY = 1
FACILITY_TAXI_POINT = 14
FACILITY_TAXI_PARKING = 15
FACILITY_TAXI_PATH = 16
FACILITY_TAXI_NAME = 17
FACILITY_WAYPOINT = 21

AIRPORT_DEFINITION_ID = 1201
WAYPOINT_DEFINITION_ID = 1202


class FacilityRequestError(RuntimeError):
    """A facility could not be read from MSFS."""


class SimConnectFacilityClient:
    """Facility-data requests sharing an existing Python-SimConnect session."""

    def __init__(self, simconnect):
        self.simconnect = simconnect
        self.raw_dll = simconnect.dll.SimConnect
        self.condition = threading.Condition()
        self.pending = {}
        self.next_request_id = 15000
        self._request_lock = threading.Lock()
        self._bind_functions()
        self._install_dispatch_hook()
        try:
            self._define_airport()
            self._define_waypoint()
        except Exception:
            # Restore the library's callback if a facility definition is rejected.
            self.simconnect.my_dispatch_proc_rd = self._original_dispatch_callback
            raise

    def _bind_functions(self):
        try:
            self.add_to_definition = self.raw_dll.SimConnect_AddToFacilityDefinition
        except AttributeError as exc:
            raise FacilityRequestError(
                "The SimConnect.dll currently loaded does not export "
                "SimConnect_AddToFacilityDefinition. The Python-SimConnect bundled DLL "
                "is too old for airport/waypoint facility data. Select the native "
                "SimConnect.dll from the MSFS 2024 SDK under Settings > Application Settings."
            ) from exc
        self.add_to_definition.restype = ctypes.c_long
        self.add_to_definition.argtypes = [
            ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD, ctypes.c_char_p
        ]

        try:
            self.request_facility = self.raw_dll.SimConnect_RequestFacilityData_EX1
            self.request_facility.restype = ctypes.c_long
            self.request_facility.argtypes = [
                ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD, ctypes.wintypes.DWORD,
                ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char
            ]
            self.request_facility_ex1 = True
        except AttributeError:
            try:
                self.request_facility = self.raw_dll.SimConnect_RequestFacilityData
                self.request_facility.restype = ctypes.c_long
                self.request_facility.argtypes = [
                    ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD, ctypes.wintypes.DWORD,
                    ctypes.c_char_p, ctypes.c_char_p
                ]
                self.request_facility_ex1 = False
            except AttributeError as exc:
                raise FacilityRequestError(
                    "The selected SimConnect.dll exports no facility request function. "
                    "Choose the native SimConnect.dll in the MSFS 2024 SDK's "
                    r"SimConnect SDK\lib folder."
                ) from exc

    def _install_dispatch_hook(self):
        original = self.simconnect.my_dispatch_proc_rd

        def dispatch(p_data, cb_data, context):
            try:
                self._handle_facility_message(p_data)
            except Exception as exc:  # A malformed packet must not kill SimConnect's dispatch thread.
                print("Facility data dispatch warning:", exc)
            if p_data.contents.dwID <= LAST_LIBRARY_RECV_ID:
                original(p_data, cb_data, context)

        callback_type = self.simconnect.dll.DispatchProc
        self._dispatch_callback = callback_type(dispatch)
        self._original_dispatch_callback = original
        self.simconnect.my_dispatch_proc_rd = self._dispatch_callback

    def _add_fields(self, definition_id, fields):
        for field_name in fields:
            result = self.add_to_definition(
                self.simconnect.hSimConnect, definition_id, field_name.encode("ascii")
            )
            result_value = result.value if hasattr(result, "value") else int(result)
            if result_value != 0:
                raise FacilityRequestError(
                    f"SimConnect rejected facility definition field {field_name!r} "
                    f"(HRESULT 0x{result_value & 0xffffffff:08X})."
                )

    def _define_airport(self):
        fields = [
            "OPEN AIRPORT", "LATITUDE", "LONGITUDE", "N_RUNWAYS", "N_TAXI_POINTS",
            "N_TAXI_PARKINGS", "N_TAXI_PATHS", "N_TAXI_NAMES",
            "OPEN RUNWAY", "LATITUDE", "LONGITUDE", "ALTITUDE", "HEADING", "LENGTH",
            "WIDTH", "PRIMARY_NUMBER", "PRIMARY_DESIGNATOR", "SECONDARY_NUMBER",
            "SECONDARY_DESIGNATOR", "CLOSE RUNWAY",
            "OPEN TAXI_NAME", "NAME", "CLOSE TAXI_NAME",
            "OPEN TAXI_POINT", "TYPE", "BIAS_X", "BIAS_Z", "CLOSE TAXI_POINT",
            "OPEN TAXI_PARKING", "TYPE", "TAXI_POINT_TYPE", "NAME", "SUFFIX",
            "NUMBER", "HEADING", "RADIUS", "BIAS_X", "BIAS_Z", "CLOSE TAXI_PARKING",
            "OPEN TAXI_PATH", "TYPE", "RUNWAY_NUMBER", "RUNWAY_DESIGNATOR",
            "START", "END", "NAME_INDEX", "CLOSE TAXI_PATH",
            "CLOSE AIRPORT",
        ]
        self._add_fields(AIRPORT_DEFINITION_ID, fields)

    def _define_waypoint(self):
        fields = [
            "OPEN WAYPOINT", "LATITUDE", "LONGITUDE", "ALTITUDE", "ICAO", "REGION", "TYPE",
            "CLOSE WAYPOINT",
        ]
        self._add_fields(WAYPOINT_DEFINITION_ID, fields)

    def _handle_facility_message(self, p_data):
        address = ctypes.addressof(p_data.contents)
        base = ctypes.string_at(address, 12)
        _size, _version, message_id = struct.unpack("<III", base)
        if message_id == RECV_FACILITY_DATA:
            head = ctypes.string_at(address, 40)
            values = struct.unpack("<IIIIIII?3xII", head)
            size, _version, _id, request_id, _unique, _parent, facility_type, is_list, item_index, list_size = values
            payload_size = max(0, min(int(size) - 40, 65536))
            payload = ctypes.string_at(address + 40, payload_size) if payload_size else b""
            with self.condition:
                pending = self.pending.get(int(request_id))
                if pending is not None:
                    pending["messages"].append({
                        "type": int(facility_type),
                        "is_list": bool(is_list),
                        "index": int(item_index),
                        "list_size": int(list_size),
                        "payload": payload,
                    })
                    self.condition.notify_all()
        elif message_id == RECV_FACILITY_DATA_END:
            if len(base) < 12:
                return
            request_id = struct.unpack_from("<I", ctypes.string_at(address, 16), 12)[0]
            with self.condition:
                pending = self.pending.get(int(request_id))
                if pending is not None:
                    pending["done"] = True
                    self.condition.notify_all()
        elif message_id == RECV_FACILITY_MINIMAL_LIST:
            raw = ctypes.string_at(address, max(28, min(int(struct.unpack("<III", base)[0]), 65536)))
            if len(raw) < 28:
                return
            request_id, array_size, _entry, _out_of = struct.unpack_from("<IIII", raw, 12)
            entries = []
            stride = 40  # SIMCONNECT_ICAO plus latitude/longitude/altitude.
            for index in range(min(array_size, 4096)):
                offset = 28 + index * stride
                if offset + stride > len(raw):
                    break
                try:
                    typ, ident, region, _airport, lat, lon, alt = struct.unpack_from(
                        "<c6s3s5s1xddd", raw, offset
                    )
                    entries.append({
                        "type": typ.decode("ascii", "ignore"),
                        "ident": ident.split(b"\0", 1)[0].decode("ascii", "ignore").strip(),
                        "region": region.split(b"\0", 1)[0].decode("ascii", "ignore").strip(),
                        "lat": lat, "lon": lon, "alt": alt,
                    })
                except struct.error:
                    break
            with self.condition:
                pending = self.pending.get(int(request_id))
                if pending is not None:
                    pending["minimal"].extend(entries)
                    self.condition.notify_all()

    def _next_id(self):
        with self._request_lock:
            self.next_request_id += 1
            if self.next_request_id > 0x7FFFFFFF:
                self.next_request_id = 15001
            return self.next_request_id

    def _request(self, definition_id, ident, region="", type_char=None, timeout=18):
        request_id = self._next_id()
        with self.condition:
            self.pending[request_id] = {"messages": [], "minimal": [], "done": False}
        try:
            args = [self.simconnect.hSimConnect, definition_id, request_id,
                    ident.encode("ascii"), region.encode("ascii")]
            if self.request_facility_ex1:
                args.append((type_char or "\0").encode("ascii"))
            result = self.request_facility(*args)
            result_value = result.value if hasattr(result, "value") else int(result)
            if result_value != 0:
                raise FacilityRequestError(
                    f"SimConnect could not request {ident} (HRESULT 0x{result_value & 0xffffffff:08X})."
                )
            deadline = time.monotonic() + timeout
            with self.condition:
                pending = self.pending[request_id]
                while not pending["done"]:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise FacilityRequestError(
                            f"MSFS did not return facility data for {ident} before the timeout. "
                            "Make sure MSFS 2024 is fully loaded into the world."
                        )
                    self.condition.wait(min(remaining, 0.5))
                return pending["messages"], pending["minimal"]
        finally:
            with self.condition:
                self.pending.pop(request_id, None)

    @staticmethod
    def _decode_string(raw, length):
        return raw[:length].split(b"\0", 1)[0].decode("utf-8", "replace").strip()

    @staticmethod
    def _offset_to_position(airport_position, east_m, north_m):
        lat0, lon0 = airport_position
        lat = lat0 + north_m / 111320.0
        cosine = max(0.01, abs(math.cos(math.radians(lat0))))
        lon = lon0 + east_m / (111320.0 * cosine)
        return lat, lon

    @staticmethod
    def _parking_label(name_code, suffix_code, number):
        labels = {
            0: "", 1: "PARKING", 2: "N PARKING", 3: "NE PARKING", 4: "E PARKING",
            5: "SE PARKING", 6: "S PARKING", 7: "SW PARKING", 8: "W PARKING",
            9: "NW PARKING", 10: "GATE", 11: "DOCK",
        }
        if 12 <= name_code <= 37:
            base = "GATE " + chr(ord("A") + name_code - 12)
        else:
            base = labels.get(name_code, "PARKING")
        if not base and 12 <= suffix_code <= 37:
            base = "GATE " + chr(ord("A") + suffix_code - 12)
        elif suffix_code and suffix_code != name_code and suffix_code in labels and labels[suffix_code] not in base:
            base = (base + " " + labels[suffix_code]).strip()
        return f"{base} {number}".strip() if number else (base or "PARKING")

    @staticmethod
    def _runway_designator(value):
        return {0: "", 1: "L", 2: "R", 3: "C", 4: "", 5: "A", 6: "B"}.get(int(value), "")

    @classmethod
    def _runway_end_name(cls, number, designator):
        number = int(number)
        if not 1 <= number <= 36:
            return ""
        return f"{number:02d}{cls._runway_designator(designator)}"

    @staticmethod
    def _runway_endpoint(center, heading_deg, distance_m):
        radius = 6371008.8
        angular = max(0.0, float(distance_m)) / radius
        bearing = math.radians(float(heading_deg) % 360.0)
        lat1, lon1 = math.radians(center[0]), math.radians(center[1])
        lat2 = math.asin(math.sin(lat1) * math.cos(angular) +
                         math.cos(lat1) * math.sin(angular) * math.cos(bearing))
        lon2 = lon1 + math.atan2(math.sin(bearing) * math.sin(angular) * math.cos(lat1),
                                 math.cos(angular) - math.sin(lat1) * math.sin(lat2))
        return math.degrees(lat2), (math.degrees(lon2) + 540.0) % 360.0 - 180.0

    def request_airport(self, icao, timeout=25):
        messages, _minimal = self._request(
            AIRPORT_DEFINITION_ID, icao.upper(), "", timeout=timeout
        )
        airport_position = None
        taxi_points, parking_records, paths, taxi_names, runway_records = {}, {}, {}, {}, {}
        taxi_point_count = 0
        for message in messages:
            kind, index, payload = message["type"], message["index"], message["payload"]
            try:
                if kind == FACILITY_AIRPORT and len(payload) >= 36:
                    lat, lon, _n_runways, taxi_point_count, _n_parking, _n_paths, _n_names = struct.unpack_from(
                        "<ddiiiii", payload, 0
                    )
                    airport_position = (float(lat), float(lon))
                elif kind == FACILITY_RUNWAY and len(payload) >= 52:
                    runway_records[index] = struct.unpack_from("<dddfffiiii", payload, 0)
                elif kind == FACILITY_TAXI_NAME and len(payload) >= 32:
                    taxi_names[index] = self._decode_string(payload, 32)
                elif kind == FACILITY_TAXI_POINT and len(payload) >= 12:
                    point_type, bias_x, bias_z = struct.unpack_from("<iff", payload, 0)
                    taxi_points[index] = {"type": point_type, "east": bias_x, "north": bias_z}
                elif kind == FACILITY_TAXI_PARKING and len(payload) >= 36:
                    values = struct.unpack_from("<5iffff", payload, 0)
                    parking_records[index] = {
                        "type": values[0], "point_type": values[1], "name": values[2],
                        "suffix": values[3], "number": values[4], "heading": values[5],
                        "radius": values[6], "east": values[7], "north": values[8],
                    }
                elif kind == FACILITY_TAXI_PATH and len(payload) >= 24:
                    paths[index] = struct.unpack_from("<6i", payload, 0)
            except (ValueError, struct.error, OverflowError) as exc:
                print("Skipping malformed airport facility item:", kind, index, exc)

        if airport_position is None:
            raise FacilityRequestError(
                f"MSFS did not return an airport record for {icao}. Check the ICAO and make sure the simulator is fully loaded."
            )

        nodes = {}
        for index, point in taxi_points.items():
            nodes[index] = self._offset_to_position(
                airport_position, point["east"], point["north"]
            )
        parking = []
        parking_types = {
            1: "RAMP_GA", 2: "RAMP_GA_SMALL", 3: "RAMP_GA_MEDIUM", 4: "RAMP_GA_LARGE",
            5: "RAMP_CARGO", 6: "RAMP_MIL_CARGO", 7: "RAMP_MIL_COMBAT",
            8: "GATE_SMALL", 9: "GATE_MEDIUM", 10: "GATE_HEAVY", 11: "DOCK_GA",
            12: "FUEL", 13: "VEHICLE", 14: "RAMP_GA_EXTRA", 15: "GATE_EXTRA",
        }
        for index, item in parking_records.items():
            position = self._offset_to_position(
                airport_position, item["east"], item["north"]
            )
            node_id = int(taxi_point_count) + int(index)
            nodes[node_id] = position
            label = self._parking_label(item["name"], item["suffix"], item["number"])
            parking.append({
                "id": f"P{index}", "tags": {
                    "ref": label, "name": label, "local_ref": str(item["number"] or ""),
                    "parking_type": parking_types.get(item["type"], "UNKNOWN"),
                    "description": parking_types.get(item["type"], "Parking stand").replace("_", " "),
                },
                "pos": position,
            })

        ways = []
        explicit_runway_data = False
        for index, runway in runway_records.items():
            lat, lon, _altitude_m, heading, length_m, _width_m, primary_no, primary_designator, secondary_no, secondary_designator = runway
            if not (-90 <= lat <= 90 and -180 <= lon <= 180 and 0 < length_m < 15000):
                continue
            center = (float(lat), float(lon))
            first = self._runway_endpoint(center, heading + 180.0, length_m / 2.0)
            second = self._runway_endpoint(center, heading, length_m / 2.0)
            primary = self._runway_end_name(primary_no, primary_designator)
            secondary = self._runway_end_name(secondary_no, secondary_designator)
            label = "/".join(part for part in (primary, secondary) if part) or "RUNWAY"
            ways.append({
                "id": f"R{index}",
                "tags": {"aeroway": "runway", "ref": label, "name": label,
                         "primary_end": primary, "secondary_end": secondary},
                "node_ids": [], "coords": [first, second],
            })
            explicit_runway_data = True

        runway_designators = {0: "", 1: "L", 2: "R", 3: "C", 4: "", 5: "A", 6: "B"}
        taxi_path_runways = []
        for index, path in paths.items():
            path_type, runway_number, runway_designator, start, end, name_index = path
            # A parking path's END is an index into the parking list, not the taxi points.
            if path_type == TAXI_PATH_PARKING:
                end += int(taxi_point_count)
            if start not in nodes or end not in nodes:
                continue
            if start == end:
                continue
            if path_type == 2:
                suffix = runway_designators.get(runway_designator, "")
                runway_ref = f"{runway_number:02d}{suffix}" if 1 <= runway_number <= 36 else "RUNWAY"
                taxi_path_runways.append({
                    "id": f"S{index}", "tags": {"aeroway": "runway", "ref": runway_ref, "name": runway_ref},
                    "node_ids": [start, end], "coords": [nodes[start], nodes[end]],
                })
            elif path_type in (1, 3, 4):
                taxi_name = taxi_names.get(name_index, "")
                tags = {"aeroway": "taxiway", "ref": taxi_name, "name": taxi_name,
                        "sim_path_type": str(path_type)}
                ways.append({
                    "id": f"S{index}", "tags": tags,
                    "node_ids": [start, end], "coords": [nodes[start], nodes[end]],
                })

        # Prefer explicit runway records. Taxi-path runway segments are a fallback
        # for scenery where the simulator does not expose the runway child records.
        if not explicit_runway_data:
            ways.extend(taxi_path_runways)

        if not ways:
            raise FacilityRequestError(
                f"MSFS returned airport {icao}, but its facility data contains no usable runway or taxiway geometry. "
                "The installed scenery may not provide detailed airport facility records."
            )
        return ways, nodes, parking

    def airport_position(self, icao, timeout=15):
        messages, _minimal = self._request(AIRPORT_DEFINITION_ID, icao.upper(), "", timeout=timeout)
        for message in messages:
            if message["type"] == FACILITY_AIRPORT and len(message["payload"]) >= 16:
                return struct.unpack_from("<dd", message["payload"], 0)
        raise FacilityRequestError(f"Airport {icao} was not found.")

    def resolve_waypoint(self, ident, region="", timeout=15, near=None):
        ident = str(ident or "").strip().upper()
        region = str(region or "").strip().upper()
        if not (1 <= len(ident) <= 5 and ident.isalnum()):
            raise FacilityRequestError("Enter the actual waypoint ID (up to five letters/numbers), not a custom label.")
        if len(region) > 2 or (region and not region.isalnum()):
            raise FacilityRequestError("Region must be a one- or two-character alphanumeric code, for example EG or K6.")
        messages, minimal = self._request(
            WAYPOINT_DEFINITION_ID, ident, region, type_char="W", timeout=timeout
        )
        candidates = []
        for message in messages:
            if message["type"] != FACILITY_WAYPOINT:
                continue
            payload = message["payload"]
            if len(payload) < 44:
                continue
            try:
                lat, lon, altitude, code, found_region, _kind = struct.unpack_from(
                    "<ddd8s8si", payload, 0
                )
                code = self._decode_string(code, 8).upper()
                found_region = self._decode_string(found_region, 8).upper()
                if code and code != ident:
                    continue
                if region and found_region and found_region != region:
                    continue
                if -90 <= lat <= 90 and -180 <= lon <= 180:
                    candidates.append({"ident": ident, "region": found_region,
                                       "position": (float(lat), float(lon)),
                                       "altitude_m": float(altitude)})
            except struct.error:
                continue
        def distance(item):
            lat, lon = item["position"]
            east = ((lon - near[1] + 180) % 360 - 180) * math.cos(math.radians(near[0]))
            return math.hypot(lat - near[0], east)

        if near and not region:  # several matches: take the one closest to the previous fix
            for other in {item.get("region", "") for item in minimal
                          if item.get("ident", "").upper() == ident} - {""}:
                try:
                    candidates.append(self.resolve_waypoint(ident, other, timeout))
                except FacilityRequestError:
                    pass
        if near and candidates:
            return min(candidates, key=distance)
        if candidates:
            # A request with no region can return more than one match. Keep the first
            # only when the simulator actually returned a single unambiguous record.
            unique = {(item["region"], item["position"]) for item in candidates}
            if len(unique) > 1:
                regions = ", ".join(sorted({item["region"] or "(no region)" for item in candidates}))
                raise FacilityRequestError(
                    f"Waypoint ID {ident} is ambiguous in MSFS navdata. Enter its region ({regions}) and look it up again."
                )
            return candidates[0]
        if minimal:
            choices = sorted({item.get("region", "") for item in minimal if item.get("ident", "").upper() == ident})
            if choices:
                choices_text = ", ".join(choice or "(no region)" for choice in choices)
                raise FacilityRequestError(
                    f"Waypoint ID {ident} has multiple matches. Enter its region: {choices_text}."
                )
        raise FacilityRequestError(
            f"Waypoint ID {ident} was not found in the MSFS navigation database. Check the fix spelling and region."
        )
