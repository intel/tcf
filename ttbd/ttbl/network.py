#! /usr/bin/env python3

import subprocess

import commonl
import ttbl.power


# linux/include/if.h
IFNAMSIZ = 16

def ifname_safe_make(ifname: str, prefix: str = "ttbd_", max_len: int = IFNAMSIZ):
    if len(ifname) >= max_len:
        id_len = max_len - len(prefix) - 1
        assert id_len > 4, \
            f"BUG! only {id_len} chars left for unique NIC IDs; need 4 at least"

        ifname = f"{prefix}{commonl.mkid(ifname, l = id_len)}"
    return ifname


def ifname_resolve(ifname: str, physical: bool = True):
    # ifname can be
    # - *default*: the interface serving the default route
    # - *a network itnerface name:
    # - *MAC*: a mac address of an interface
    if ifname == "default":
        # network configuration's default route.
        #
        # We query iproute2 and parse the token after "dev" in lines that start
        # with "default". Typical outputs:
        #
        ##  $ ip -4 route show default
        ##  default via 192.168.1.1 dev eno1 proto dhcp metric 100
        ##
        ##  $ ip -6 route show default
        ##  default via fe80::1 dev eno1 proto ra metric 100 pref medium
        ##
        ##  $ ip -6 route show default
        ##  default dev ppp0 metric 1024 pref medium
        #
        # Pick up the stuff after *dev*, pretty much
        for cmd in (
                [ "ip", "-4", "route", "show", "default" ],
                [ "ip", "-6", "route", "show", "default" ],
        ):
            try:
                out = subprocess.check_output(cmd, text = True,
                                              stderr = subprocess.DEVNULL)
            except (subprocess.CalledProcessError, FileNotFoundError):
                continue
            for line in out.splitlines():
                parts = line.split()
                if "dev" in parts:
                    i = parts.index("dev")
                    if i + 1 < len(parts):
                        return parts[i + 1]
                    return None

    elif commonl.macaddr_regex(ifname):
        # it's a MAC address
        ifname = commonl.if_find_by_mac(ifname)
        if ifname == None:
            raise FileNotFoundError(
                f"no network interface matches {'physical ' or ''}"
                f" MAC address {ifname}")
        return ifname

    else:
        # it's an interface name
        if commonl.if_present(ifname):
            return ifname
        raise FileNotFoundError(
                f"no network interface {ifname} foun")


commonl.ifname_safe_make = ifname_safe_make
commonl.ifname_resolve = ifname_resolve



class macvtap_c(ttbl.power.impl_c):
    """
    FIXME

    :param str nic_mac_addr:

      - *default*: use the NIC that has the default route
    """
    def __init__(self, ifname: str = "default",
                 ifname_macvtap: str = None,
                 mac_addr: str = None,
                 **kwargs):
        # FIXME: verify *default* or mac address or ifname
        ttbl.power.impl_c.__init__(self, **kwargs)
        self.ifname = ifname
        self.ifname_macvtap = ifname_macvtap
        if mac_addr != None:
            assert commonl.macaddr_regex(ifname), \
                f"macvtap_c: mac_addr {mac_addr} is not a valid MAC address"
        self.mac_addr = mac_addr
        self.upid_set(
            "Virtual network over tun/tap device",
            name = "tuntap",
            ifname = ifname,
            ifname_macvtap = ifname_macvtap,
            mac_addr = mac_addr
        )



    def target_setup(self, target, iface_name, component):
        # property "instrumentation.[0-9a-z]+.ifname" has to be admin
        # protected, which it is already by ttbd.admin_required
        # defaults
        pass



    def on(self, target, component):

        if not commonl.prctl_cap_get_effective() & 1 << 12:
            # If we don't have network setting privilege,
            # don't even go there
            # CAP_NET_ADMIN is 12 (from /usr/include/linux/prctl.h.
            #
            # Fail here (upon use) instead of during server startup,
            # because maybe we don't really care about it and we have
            # a default configuration with the thargets that would
            # need this.
            raise RuntimeError("daemon lacks CAP_NET_ADMIN: unable to"
                               " add networking capabilities ")


        ##  $ ip link add link ${ifname} name ${NAME} type macvtap mode bridge
        ## $ ip link set ${NAME} up
        ifname = target.property_get(
            f"instrumentation.{self.upid_index}.ifname", self.ifname)
        ifname = commonl.ifname_resolve(ifname)
        if self.ifname_macvtap == None:
            ifname_macvtap = commonl.ifname_safe_make(f"{target.id}-{component}")
        else:
            ifname_macvtap = self.ifname_macvtap

        target.log.info(f"network_tap_pc/{ifname_macvtap}: configuring")
        commonl.if_remove_maybe(ifname_macvtap)	# ensure no leftovers
        subprocess.check_call(
            [
                "ip", "link", "add", "link", ifname, "name", ifname_macvtap,
                "type", "macvtap", "mode", "bridge"
            ],
            stderr = subprocess.STDOUT)
        if self.mac_addr != None:
            subprocess.check_call(
                [
                    "ip", "link", "set", ifname_macvtap, "address", self.mac_addr
                ],
                stderr = subprocess.STDOUT)
        subprocess.check_call(
            [
                "ip",  "link", "set", ifname_macvtap, "up",
            ],
            stderr = subprocess.STDOUT)



    def off(self, target, component):
        if self.ifname_macvtap == None:
            ifname_macvtap = commonl.ifname_safe_make(f"{target.id}-{component}")
        else:
            ifname_macvtap = self.ifname_macvtap
        target.log.info(f"macvtap/{ifname_macvtap}: removing")
        commonl.if_remove_maybe(ifname_macvtap)



    def get(self, target, component):
        if self.ifname_macvtap == None:
            ifname_macvtap = commonl.ifname_safe_make(f"{target.id}-{component}")
        else:
            ifname_macvtap = self.ifname_macvtap
        target.log.info(f"macvtap/{ifname_macvtap}: checking power")
        if not commonl.if_present(ifname_macvtap):
            target.log.info(f"macvtap/{ifname_macvtap}: not configured, off")
            return False
        # FIXME: check it is UP
        target.log.info(f"macvtap/{ifname_macvtap}: configured, on")
        return True
