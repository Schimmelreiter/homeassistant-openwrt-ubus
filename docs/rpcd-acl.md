# rpcd permissions for vnstat, LEDs and wifi switches

The vnstat sensors, the LED lights and the wireless network switches read and write
files through ubus `file.*`. rpcd checks those against its ACLs, also against the
resolved path of a `/sys/class/leds` symlink. Without these permissions the entities
are simply not created (vnstat) or the LEDs are left out.

`/usr/share/rpcd/acl.d/homeassistant-openwrt-ubus.json` on each router:

```json
{
  "homeassistant-openwrt-ubus": {
    "description": "Home Assistant openwrt_ubus: vnstat, LEDs, wifi reload",
    "read": {
      "file": {
        "/usr/bin/vnstat": ["exec"],
        "/sbin/wifi": ["exec"],
        "/sys/class/leds": ["list"],
        "/sys/class/leds/*/brightness": ["read"],
        "/sys/class/leds/*/max_brightness": ["read"],
        "/sys/class/leds/*/trigger": ["read"],
        "/sys/devices/*/leds/*/brightness": ["read"],
        "/sys/devices/*/leds/*/max_brightness": ["read"],
        "/sys/devices/*/leds/*/trigger": ["read"]
      }
    },
    "write": {
      "file": {
        "/sys/class/leds/*/brightness": ["write"],
        "/sys/class/leds/*/trigger": ["write"],
        "/sys/devices/*/leds/*/brightness": ["write"],
        "/sys/devices/*/leds/*/trigger": ["write"]
      }
    }
  }
}
```

The login in `/etc/config/rpcd` needs this group in its `read`/`write` lists (or `*`).
Then `/etc/init.d/rpcd reload`, and add the file to `/etc/sysupgrade.conf` so a firmware
upgrade keeps it. For vnstat: `apk add vnstat2` (or `opkg install vnstat2`), list the
interfaces in `/etc/config/vnstat`; on jffs2 flash set `CheckDiskSpace 0` in
`/etc/vnstat.conf`, vnstatd misreads the free space there.
