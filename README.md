![Polychromatic](.github/logo.svg)

An open source RGB lighting management front-end application to customise
[OpenRazer] peripherals on GNU/Linux.

[![Build Status](https://github.com/polychromatic/polychromatic/actions/workflows/main.yml/badge.svg?branch=master&event=push)](https://github.com/polychromatic/polychromatic/actions?query=branch%3Amaster+event%3Apush)
[![Current Release](https://img.shields.io/github/release/polychromatic/polychromatic.svg)](https://github.com/polychromatic/polychromatic/releases)

![Screenshot of Polychromatic v0.7.0 Controller](.github/controller@2x.webp)

### [https://polychromatic.app](https://polychromatic.app)


## About

Polychromatic is a front-end for managing lighting, RGB effects and device properties
for Razer keyboards, mice, keypads. This project has a long-term
ambition to support peripherals from other brands too.

[View Features](https://polychromatic.app/features/) |
[View Screenshots](https://polychromatic.app/screenshots/) |
[View FAQs and Documentation](https://docs.polychromatic.app/)


## Device Support

Polychromatic on its own is just a frontend, it currently needs [OpenRazer]
installed to provide the actual communication with the hardware. Both projects only
run on Linux distributions.

[View Supported Devices](https://polychromatic.app/devices/)


## Download

Instructions for each supported Linux distro are provided on the website:

* <https://polychromatic.app/download/>

Installing packages from a software repository is recommended as this will keep
the software up-to-date, and your package system will keep track of dependencies.


## Fan Control (Razer Blade)

Polychromatic includes an optional **Fan** tab for supported Razer Blade
laptops. It controls fan modes, performance profiles, battery-level fan bands
and the Battery Health Optimizer through a privileged background daemon
(`polychromatic-fan-daemon`) listening on a local Unix socket. The tray applet
also provides a **Performance Profile** submenu (Balanced, Gaming, Silent and
Custom) and a shortcut to the Fan tab when the daemon is available.

The daemon is installed as `polychromatic-fan.service`. After installation:

```sh
sudo systemctl enable --now polychromatic-fan.service
```

The service unit keeps `/usr`, `/boot` and `/etc` read-only with
`ProtectSystem=full` while leaving `/run` writable for the Unix socket and
instance lock file (`/run/polychromatic-fan.sock` and
`/run/polychromatic-fan.lock`). Fan RPM telemetry reports the EC's measured
fan speed rather than its target setpoint.

The socket is accessible to members of the `openrazer` group (or the
`polychromatic-fan` group when OpenRazer's group is not present). Add your
user to one of those groups and sign in again:

```sh
sudo gpasswd -a "$USER" openrazer
```

Fan and performance commands are sent directly to the Razer EC over hidraw.
Stop any other tool that controls the EC fan (such as `fangd`) before enabling
this service. A thermal failsafe is always enforced by the daemon and overrides
software fan control at high temperatures or when the CPU temperature sensor
is unavailable.

For development or UI testing without Razer hardware, run the daemon in mock
mode and point the controller at its socket:

```sh
POLYCHROMATIC_FAN_MOCK=1 POLYCHROMATIC_FAN_SOCKET=/tmp/polychromatic-fan.sock \
    polychromatic-fan-daemon --mock --group "$(id -gn)" \
    --state /tmp/polychromatic-fan-state.json &
POLYCHROMATIC_FAN_SOCKET=/tmp/polychromatic-fan.sock \
    polychromatic-controller --open fan
```


## Something not working?

Occasionally, issues are caused by an improper [OpenRazer] driver installation.
Polychromatic includes a troubleshooter to identify common problems.
[See our FAQs on OpenRazer](https://docs.polychromatic.app/openrazer/#my-device-is-showing-up-as-unrecognised)
if your device is not showing up or shows an error when changing settings.

For bugs specific to Polychromatic, [please raise an issue here](https://github.com/polychromatic/polychromatic/issues/).


## Contributing

See [DEVELOPMENT.md](DEVELOPMENT.md) for instructions on running
the software locally.


## Translations

The software can speak multiple languages!
[Here's a guide](https://docs.polychromatic.app/translations/) if you'd like to contribute.


## Donations

If you love this software and wish to leave a little something to excite the
developer, you're welcome to do so [via paypal.me](https://www.paypal.me/LukeHorwell).
Thank you for your generosity!

[OpenRazer]: https://openrazer.github.io
