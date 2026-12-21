# UniFi Protect Alarm Hub (Home Assistant)

Exposes a UniFi Protect **Alarm Hub** in Home Assistant — wired input zones as
`binary_sensor` entities, output channels as `switch` entities, and (optionally)
an **alarm control panel** that arms and disarms it. The official `unifiprotect`
integration (Home Assistant 2026.12) fires *event* entities for the hub and has
its own arming panels; it does not show the live state of a zone, output, tamper
or battery. The two run side by side.

**Self-contained:** this component talks to the UniFi Protect **public
integration API** directly over its own small HTTP client, with no `uiprotect`
dependency. It therefore runs side by side with the official UniFi Protect
integration without any shared-library version conflict.

> **0.4.0 is a release candidate.** It runs against real alarm hubs on Protect
> 7.4, and the fix for
> [#5](https://github.com/hughwf/hass-unifi-protect-alarm-hub/issues/5) has been
> confirmed on a second install. See [Status](#status) for what has not been
> seen on real hardware yet. Please file issues with debug logs.

## Requirements
- Home Assistant **2025.11 or newer**. Earlier versions cannot run this: the
  entity plumbing it uses arrived in 2025.3 and the coordinator locking it
  relies on in 2025.11. HACS will not offer the update below that floor.
- A UniFi OS console running Protect with an adopted **Alarm Hub**. Developed
  against Protect 7.3.74 and 7.4.119.
- A Protect **API key** (UniFi OS → Settings → Control Plane → Integrations).

## Install (HACS custom repository)
1. HACS → ⋮ → Custom repositories → add `https://github.com/hughwf/hass-unifi-protect-alarm-hub`, category **Integration**.
2. Install "UniFi Protect Alarm Hub", restart Home Assistant.
3. Settings → Devices & Services → Add Integration → "UniFi Protect Alarm Hub".

Release candidates are published as GitHub pre-releases. HACS only offers them
if pre-releases are turned on for this repository.

## Configuration
- **Host** — IP/hostname of the UniFi OS console running Protect. Pasting a
  browser URL works; a port in the address wins over the port box. Anything that
  would resolve somewhere other than what you typed is refused on the field
  rather than quietly reaching a different machine with your API key.
- **Port** — default 443
- **API key** — UniFi OS → Settings → Control Plane → Integrations
- **Verify SSL** — default off (self-signed console certs)

If the API key is rotated or revoked, Home Assistant offers **Reauthenticate**;
if the console moves, **Reconfigure** changes its address. Reconfigure refuses a
console that shares no hardware with the entry, so it cannot silently repoint an
entry at different hardware and orphan the entities your automations name.

## Arming and disarming (Global Alarm Manager)
The Alarm Hub forces UniFi's **Global Alarm Manager**, and in that mode the
Protect API refuses to set the arm profile directly. What it does allow is firing
an Alarm Manager alarm whose trigger is a **webhook**, so arming from Home
Assistant works by pointing this integration at alarms you create in Protect:

1. In **Protect → Alarm Manager**, create one alarm per action you want, each with
   **Trigger = Webhook**:
   - **Action = Arm**, choosing the profile → your *Away* alarm
   - **Action = Arm**, choosing a different profile → your *Night* alarm
   - **Action = Disarm** → your *Disarm* alarm
2. Copy each alarm's **Trigger ID**.
3. In Home Assistant: Settings → Devices & Services → UniFi Protect Alarm Hub →
   **Configure**, and paste each ID into its field. Leave a field blank to omit
   that action. Saving reloads the integration.

An `alarm_control_panel` entity then appears, offering only the actions you
configured. With every field blank there is no panel, because a panel that
cannot act would just repeat the *Armed* sensor. The sensors and the output
switches work either way. Clearing every field later removes the panel again,
along with any name or area you gave it.

Home Assistant offers *Disarm* on every alarm panel. If you left the Disarm
field blank, pressing it returns an error that says no Trigger ID is configured.

**Away or Night.** The hub reports *whether* it is armed but not *which*
profile, so the panel shows the profile **Home Assistant last armed**: press
*Arm Night* and it reads *armed night* until the hub disarms, across restarts.
A hub armed from anywhere else (fob, keypad, the Protect app) reads as *armed
away* (or *armed night* if Night is the only action you configured), whichever
profile it really is.

Things it deliberately does not do:
- **No `arming`/`pending` state.** Protect does not report an exit delay, so the
  panel goes from *disarmed* straight to *armed* when the hub says so.
- **No `triggered` state.** A beeper chirping through an entry delay looks the
  same as a siren, and a panel that cries "triggered" on every arrival is worse
  than one that stays quiet. Use the output switches for a real siren.
- **Arming or disarming from elsewhere can take up to 30 seconds to show.** No
  push for arming has been seen from the console (see [Status](#status)), so a
  change made at a keypad or in the Protect app is picked up by the next poll
  (or the next zone event).
  Commands sent from Home Assistant are read back within seconds, and the hub
  is re-checked for five minutes if it is slow to act.
- **It cannot tell Away from Night when the hub is armed elsewhere.** Measured
  on real hardware, nothing the hub reports differs between the two.
- **A webhook that Protect accepts but does not act on can mislabel one arm.** If
  someone then arms from a keypad within 20 seconds, the panel shows the profile
  you pressed until the next disarm.
- **An arm the hub is slow to report (over about 15 seconds) reads as the
  default.**
  Your press is credited only if a read sees the hub armed within 20 seconds.
  The quick reads after a press end at about 15, so treat 15 as the limit.
  A slower arm still shows as armed, as *armed away* (or *armed night* if Night
  is the only action you configured).
- **It cannot check that a Trigger ID exists until you use it.** The form turns
  away anything not shaped like one (a pasted Trigger Link, say), but a mistyped
  ID surfaces as an error on the first arm/disarm attempt, which says to check
  it.
- **Commands are dropped while the panel is unavailable.** Home Assistant does
  not deliver a service call to an unavailable entity and raises no error, so an
  automation that arms when everyone leaves does nothing if the hub is
  disconnected at that moment. Have such an automation check the panel's state
  afterwards if that matters to you.

## Entities created
Per adopted alarm hub (grouped under one device):
- **Binary sensors** — one per input zone (device_class from zone type:
  motion/door/smoke/sound/safety); a *Fault* diagnostic per zone; *Tamper*,
  *Tamper alert*, *Armed*, *Connectivity*, and *Backup battery connection*
  (the last five are diagnostic entities).
- **Switches** — one per output channel (on = active; toggling calls the hub's
  trigger-output endpoint).
- **Sensors** — *Backup battery status* (ok/low/critical) and *Backup battery
  voltage*, when a backup battery is present.

Zones reported as disabled by the hub are created **disabled by default** —
enable them in the entity settings if wired. Zones, outputs and the battery
sensors appear on their own when you wire them, without reloading.

**Zone state is deliberately three-valued.** A zone reads *on* or *off* only
when the hub reports a status that means something (`alarm` / `normal`). A cut,
shorted or faulted loop reads **unknown**, not "Closed" — an alarm integration
must not affirm a secure door on a severed circuit. If you have automations
conditioned on `state == 'off'`, they will no longer fire for a broken loop; use
the per-zone *Fault* diagnostic to act on that case explicitly.

**Tamper and Tamper alert are two different things.** *Tamper* follows the
cover switch, the same "Cover Status" Protect shows for the hub. *Tamper alert*
is the console's own alert: it turns on when the cover opens and stays on after
the cover is closed, until the alert is cleared in Protect. A hub that has never
raised one has no *Tamper alert* entity until it does.

Entities go **unavailable** when their hub is not connected, rather than
continuing to publish the last thing it said.

## How updates work
Updates follow the hub rather than a poll clock. The integration holds two
Protect WebSockets and reads the hub back over REST whenever either says
something happened.

**Protect 7.4 and later.** Zone changes arrive on the **events** feed
(`/subscribe/events`) as `alarmHubEntryOpened`, `alarmHubEntryClosed` and
`alarmHubMotion` events naming the input and its new status. That status is
applied the instant the event arrives, and the hub is read back 3 and 10
seconds later to pick up anything the event did not say. The
device feeds no longer mention alarm hubs at all on 7.4, which is what
[#5](https://github.com/hughwf/hass-unifi-protect-alarm-hub/issues/5) was.

**Motion and other trip-only inputs.** Protect sends an event when a motion
input trips and nothing when it clears. While any such input reads tripped the
hub is re-read every 10 seconds until it clears, for up to 5 minutes after the
last event; an input stuck longer than that falls back to the poll.

**Before 7.4.** The device feed (`/subscribe/devices`; `/subscribe/updates` is
tried first and refused by these consoles) sends a *notification*: the hub's id and a
timestamp. The integration reads the hub back over REST in the same instant.

**Everything else is polled every 30 seconds.** Protect 7.4 has not been seen
to push anything for arming, a hub going offline, tamper, battery, or an output
the console switched itself, so those can be up to 30 seconds old. The same poll
is the fallback while a socket is down.

**The limit, honestly.** A read reports what the hub says *now*. On 7.4 a door
that opens and closes is carried by its two events, so even a short pulse is
seen. On older consoles a contact that opens and closes before the read reaches
the console is missed: a fraction of a second on a quiet hub, and about
0.8 seconds with a typical 0.3-second read when messages arrive back to back,
because reads are capped at one per read-plus-half-second so a chatty console
cannot drive REST traffic as fast as it talks.

**Events for automations.** Each new alarm-hub event the console sends is also
fired on the Home Assistant bus as `unifi_protect_alarm_hub_event`, with `type`
(for example `alarmHubMotion`), `hub_id`, `pin`, `status` and `id`. `hub_id` is
the Protect device id, not a Home Assistant device id, and is null when the
event did not name a hub this integration holds. `pin` is the number the
console sent, which is the input number on door, window and motion events.
`pin` and `status` may be null. Use it as an event trigger for inputs that trip
too briefly to show as a state. Only `alarmHubEntryOpened`,
`alarmHubEntryClosed` and `alarmHubMotion` have been captured from hardware, so
for anything else listen in Developer Tools → Events to see what yours sends.

Both sockets are kept alive with a 30-second heartbeat and reconnect with
exponential backoff, and a reconnect resyncs in full. A connection failure never
blocks setup. A drop of either socket is logged once at **warning** level (the
retries that follow stay at debug), so a silent fall back to polling is visible
in the log.

## Troubleshooting
Enable debug logging:
```yaml
logger:
  logs:
    custom_components.unifi_protect_alarm_hub: debug
```
**Arm/disarm fails with "did not accept the webhook".** The Trigger ID does not
match an Alarm Manager alarm whose trigger is *Webhook*, or the alarm was
deleted. Re-copy the ID from that alarm in Protect. Two actions cannot share an
ID, and the options form refuses it.

**Arm/disarm fails with "could not confirm".** The console gave no answer, or
a server error. It may still have acted: the panel keeps re-reading the hub and
shows what it reports, so check it before pressing again.

**The panel says *armed away* when it is armed Night.** It was armed from
outside Home Assistant, and the hub does not report which profile is in force.

If no entities appear, confirm the API key has Protect read access. A console
with no adopted alarm hub is now refused while adding the integration, and a hub
adopted afterwards appears on its own.

**A zone reads backwards (open when the door is shut).** Check the zone's
contact type in UniFi Protect — a **normally closed** (NC) contact configured as
normally open, or the reverse, inverts the status the hub reports, and this
integration shows exactly what the hub reports. This turned out to be the cause
in [#2](https://github.com/hughwf/hass-unifi-protect-alarm-hub/issues/2), where
the wording of the Protect setting was easy to read the wrong way round: fix it
on the hub and the entity follows. The raw value is on the entity's `status`
attribute (`normal` / `alarm`) if you want to confirm what is arriving.

**A state change never reached Home Assistant.** Check the log for a WebSocket
warning: while a socket is down, state only refreshes every 30 seconds, so a
zone pulse can easily pass unseen. It should reconnect on its own — please file
an issue with debug logs if it does not. With the socket up, a console older
than Protect 7.4 can still miss a short enough pulse; see *The limit, honestly*
above for the numbers.

**Leftover devices or entities.** With one exception, nothing here deletes a
device row or an entity: a hub or zone that goes away goes *unavailable*
instead, because an entity that vanishes takes every automation naming it with
it. An install that went through a rough adoption can therefore accumulate rows
you no longer want, and those have to be deleted by hand. The exception is the
alarm panel, which is removed when you clear every Trigger ID.

## Known limitations
- A hub with **no usable mac** (none reported, or the `000000000000` /
  `ffffffffffff` placeholders) is identified by its Protect device id. If such a
  hub is later re-adopted under a new id, it reads as new hardware and its old
  entities are left behind.
- A console reporting a **malformed mac** that is neither empty nor a known
  placeholder is taken at face value; if it later reports a real one, that hub
  is treated as new hardware.
- **Two hubs reporting the same mac** keep separate devices and never report or
  command each other, but which one keeps the mac-derived identity is decided by
  the order the console lists them the first time they are seen.

## Status
0.4.0 is a release candidate. It runs in a house with two alarm hubs on Protect
7.4.119, and the fix for #5 has been confirmed on a second install. The test
suite runs against mocked consoles on Home Assistant 2025.11, 2026.2 and
2026.10, including upgrades replayed from the registries earlier releases
actually wrote.

Not yet seen on real hardware:
- Glass-break, smoke, panic-button, relay and battery events. They are fired on
  the bus as they arrive, but none has been captured from a real hub.
- Whether Protect pushes arming and disarming. Until that is known, a change
  made outside Home Assistant shows on the next 30-second poll.

Please report issues with debug logs.

## License
[MIT](LICENSE)
