# Changelog

## 0.4.0-rc2

A release candidate. `0.4.0-rc1` was the first build of
[#8](https://github.com/hughwf/hass-unifi-protect-alarm-hub/pull/8) and was
never published; rc2 differs from it in the tamper sensors, in two registry
calls Home Assistant has deprecated, and in the fixes from a last review round.

Upgrading from 0.3.x needs no changes: entity ids and unique ids are the same.
- If you are on the `0.3.1-rc1` pre-release, move to this one. Its attempt at
  #5 did not fix it.
- The poll is ten times as frequent: one small local request every 30 seconds.
- The alarm control panel is opt-in. Nothing changes until Trigger IDs are
  entered under **Configure**.

### Fixed
- **Protect 7.4: zone states never updated** ([#5](https://github.com/hughwf/hass-unifi-protect-alarm-hub/issues/5)).
  On 7.4 the device feeds no longer mention alarm hubs; changes arrive on the
  events feed, which the integration now listens to. A door or window change is
  applied the instant its event arrives.
- Motion inputs, which send no event when they clear, are re-read until they do.
- A console restarting could demote a 7.4 console to the older feed for good.
- A command the console refused was reported as "Could not reach UniFi Protect".
- An output switch could settle on a reading taken before the relay moved. A
  timed or delayed output was not re-read when it started or stopped, and a
  short one read on for ten seconds after it had finished.
- While the console could not be read, any pushed change kept every entity of
  the hub available on its last reading, the armed state included. A pushed
  change now vouches only for the input it names.
- A read still in flight when the integration was unloaded could ask for a new
  API key on its behalf.
- A hub renamed in Protect kept its old device name.
- Two device-registry calls that Home Assistant removes in 2027.8 are gone.

### Changed
- The reconciling poll runs every **30 seconds** instead of 5 minutes. Protect
  7.4 has not been seen to push arming, a hub going offline, tamper, battery or an
  output the console switched itself, so this is what bounds how old they can be.
- One failed poll no longer takes every entity unavailable, a timed-out one
  included; two in a row does.

### Added
- Optional **alarm control panel** that arms and disarms through Alarm Manager
  webhooks.
- Every alarm-hub event is fired on the Home Assistant bus as
  `unifi_protect_alarm_hub_event` (`type`, `hub_id`, `pin`, `status`, `id`),
  for inputs such as a glass-break or panic button that may trip too briefly to
  show in a state.
- **Tamper alert** diagnostic binary sensor: the console's own tamper alert. It
  stays on after the cover is closed, until the alert is cleared in Protect, and
  is created once the console first reports one. *Tamper* still follows the
  cover switch, as before.
- Zones carry an `enabled` attribute: whether Protect has the input switched on.
- An MIT license. The repository had none.

Earlier releases are described on the
[releases page](https://github.com/hughwf/hass-unifi-protect-alarm-hub/releases).
