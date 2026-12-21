# Changelog

## 0.4.0-rc1

### Fixed
- **Protect 7.4: zone states never updated** ([#5](https://github.com/hughwf/hass-unifi-protect-alarm-hub/issues/5)).
  On 7.4 the device feeds no longer mention alarm hubs; changes arrive on the
  events feed, which the integration now listens to. A door or window change is
  applied the instant its event arrives.
- Motion inputs, which send no event when they clear, are re-read until they do.
- Tamper read clear while the console reported the hub tampered with.
- A console restarting could demote a 7.4 console to the older feed for good.
- A command the console refused was reported as "Could not reach UniFi Protect".
- An output switch could settle on a reading taken before the relay moved, and a
  timed output was not re-read when it dropped.
- A hub renamed in Protect kept its old device name.

### Changed
- The reconciling poll runs every **30 seconds** instead of 5 minutes. Protect
  7.4 pushes nothing for arming, a hub going offline, tamper, battery or an
  output the console switched itself, so this is what bounds how old they can be.
- One failed poll no longer takes every entity unavailable; two in a row does.

### Added
- Optional **alarm control panel** that arms and disarms through Alarm Manager
  webhooks.
- Every alarm-hub event is fired on the Home Assistant bus as
  `unifi_protect_alarm_hub_event` (`type`, `hub_id`, `input`, `status`, `id`),
  for inputs such as a glass-break or panic button that may trip too briefly to
  show in a state.
- Zones carry an `enabled` attribute: whether Protect has the input switched on.
