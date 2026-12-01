# ViewSonic Projector

A Home Assistant custom integration for controlling supported ViewSonic projectors over a local network connection.

## Installation

### HACS

1. In HACS, open **Integrations** and select the three-dot menu.
2. Choose **Custom repositories**.
3. Add this repository's GitHub URL and select **Integration** as the category.
4. Find **ViewSonic Projector** in HACS and install it.
5. Restart Home Assistant.

### Manual

Copy the `custom_components/viewsonic_projector` directory into the `custom_components` directory of your Home Assistant configuration, then restart Home Assistant.

## Configuration

After installation, go to **Settings → Devices & services → Add integration**, search for **ViewSonic Projector**, and enter:

- **Host**: the projector's IP address or hostname (or the address of your TCP-RS232 bridge).
- **Port**: the projector's TCP control port (default: `4661`).
- **Model**: the projector model. The integration currently supports PX701-4K Pro and PX748-4K.

The connection is tested before the entry is created.

The integration creates a projector media player for power, volume, mute, and input selection. Volume is exposed as 0.0-1.0 and mapped to the projector's 0-20 range. Operating temperature and light-source usage time are available as entity attributes.

## Standby behaviour

While the projector is off, only power commands are answered by the projector;
every other request returns `00 00 00 00 00 00`. The integration therefore
polls the power state first and does not send any other command while the
projector is off, warming up or cooling down. Volume, source, mute, temperature
and lamp hours read as unknown (`None`) in those states and become available
again once the projector is fully on.

Only one TCP connection is used. If your RS-232 bridge has a "multi-client"
setting, keep it in single-client mode; the integration closes the session
cleanly when it is reloaded or removed.

## Triggers

This integration does not add custom device triggers. Because the projector is
exposed as a `media_player` entity, Home Assistant's built-in media player
device triggers are available: **Turned on**, **Turned off**, **Changed
states**, and the media states (buffering/idle/paused/playing, which do not
occur for this projector). The state is polled every 2 seconds, so a trigger
can fire up to about 2 seconds after the change; "Turned on" fires when warm-up
starts and "Turned off" after cool-down completes.

## Removal

Remove the integration from **Settings → Devices & services**, then remove it from HACS (or delete `custom_components/viewsonic_projector` if installed manually) and restart Home Assistant.

## Projector command reference

See [the RS232 command table](docs/RS232-command-table.pdf) for reference material.

## Development

Protocol-level tests run without Home Assistant:

```bash
python -m unittest discover -s tests -v
```
