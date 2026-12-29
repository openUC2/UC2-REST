class CAN:
    """The other boards on the CAN bus of a master, each with its node id (1 to 127)."""

    def __init__(self, parent):
        self._parent = parent
        self.scanResults = []       # the nodes that the last scan() found

    def scan(self, timeout=10, probe_range=False, id_from=1, id_to=127):
        """Asks every node the master knows what it is.

        probe_range: also asks all ids from id_from to id_to, to find boards that no route of the
            master names yet ("deviceTypeStr": "unrouted"). Takes longer.
        Returns {"master": {"canId", "build", "fwVersion", "fwImage", "mac", "uc2"}, "count", "scan": [
            {"canId", "deviceType", "deviceTypeStr", "status", "statusStr", and as for the master}]}.
        "uc2" is the number of the protocol a node speaks; 0 or missing: it did not answer.
        """
        payload = {"scan": True}
        if probe_range:
            payload.update({"probeRange": True, "from": int(id_from), "to": int(id_to)})
        reply = self._parent.post_json("/can_act", payload, timeout=timeout)
        self.scanResults = reply["scan"]
        return reply

    def discover(self, timeout=30, id_from=1, id_to=127):
        """scan() over all ids, e.g. to find a freshly flashed board. assign_node_id_by_mac() gives it its id."""
        return self.scan(timeout=timeout, probe_range=True, id_from=id_from, id_to=id_to)

    def get_can_ids(self):
        """The node ids of the last scan."""
        return [node["canId"] for node in self.scanResults]

    def get_device_build_info(self):
        """{node id: {"build", "fwVersion", "fwImage", "mac"}} of the last scan, for the nodes that answered."""
        info = {node["canId"]: {key: node[key] for key in ("build", "fwVersion", "fwImage", "mac") if key in node}
                for node in self.scanResults}
        return {node: fields for node, fields in info.items() if fields}

    def reboot_remote(self, can_address=0, timeout=2):
        """Restarts a node; 0: the master itself."""
        return self._parent.post_json("/can_act", {"restart": int(can_address)}, timeout=timeout)

    def set_remote_node_id(self, new_id, target=None, by_mac=None, expect_mac=None, timeout=10):
        """Gives a node another id. It keeps it, and is back with it after about 0.3 s.

        target: its present id; with expect_mac only if the board there has this MAC.
        by_mac: its MAC "AA:BB:CC:DD:EE:FF" instead; the master looks for it on the bus.
        """
        if (target is None) == (by_mac is None):
            raise ValueError("set_remote_node_id needs either target or by_mac")
        payload = {"setRemoteNodeId": int(new_id)}
        if by_mac is not None:
            payload["byMac"] = str(by_mac)
        else:
            payload["target"] = int(target)
            if expect_mac is not None:
                payload["expectMac"] = str(expect_mac)
        return self._parent.post_json("/can_act", payload, timeout=timeout)

    def assign_node_id_by_mac(self, mac, new_id, timeout=10):
        """Gives the node with this MAC the id new_id, whatever id it has now."""
        return self.set_remote_node_id(new_id, by_mac=mac, timeout=timeout)
