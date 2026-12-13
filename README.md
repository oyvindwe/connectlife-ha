# ConnectLife

ConnectLife integration for Home Assistant: monitor and control Hisense, Gorenje, ASKO and other appliances that you
use with the ConnectLife app. Supported appliance types include air conditioners, heat pumps, dehumidifiers, washing
machines, tumble dryers, dishwashers, refrigerators, wine coolers, ovens, induction hobs and hoods. See
[Supported ConnectLife devices](#supported-connectlife-devices).

[![BuyMeCoffee](https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png)](https://www.buymeacoffee.com/oyvindwev)

<!-- ha-marketplace:exclude-start -->
## Installation

Use the button below, or go to **Settings** → **Marketplace** and search for "ConnectLife":

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=oyvindwe&repository=connectlife-ha&category=integration)

> [!NOTE]
> The first time you use the Marketplace, Home Assistant explains the risks of installing community-made items. Check
> **I understand the risks and agree** and select **Continue**. The install dialog also notes that ConnectLife is not
> reviewed or supported by the Home Assistant project: this is a community integration, so please report problems
> [here](https://github.com/oyvindwe/connectlife-ha/issues).

> [!TIP]
> On Home Assistant versions before 2026.11, the button opens the repository in HACS, if you have it installed.
> Otherwise, upgrade Home Assistant, or download `connectlife.zip` from the
> [latest release](https://github.com/oyvindwe/connectlife-ha/releases/latest) and unzip it into
> `<config>/custom_components/connectlife/` (you won't be notified of updates).

After installing, you need to restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

## Setup

Add "ConnectLife" as an integration in the UI, and choose how to sign in (see [Login](#login)):
- **Sign in on the ConnectLife website**, also with a Google, Apple, Facebook or Microsoft account.
- **Enter username and password** of your ConnectLife account. Users in Russia/CIS who sign in with the
  ConnectLife.TRIR app must use this option and enable the "TRIR" option.

Your devices and all their properties should show up.

## Supported ConnectLife devices

See [DEVICES.md](DEVICES.md) for the full list of supported devices. Not sure about yours? Ask in
[Discussions](https://github.com/oyvindwe/connectlife-ha/discussions/categories/q-a).

Devices without a feature-specific mapping file use the default mapping file for their device type, but may not be
fully functional until a feature-specific mapping file is provided.

Any unmapped properties will show up as sensors with names based on their properties. As there are a lot of exposed
properties, all unknown entities are disabled by default. Access the device or entity list to view sensors and enable.

> [!TIP]
> Please contribute PRs with [mapping files](custom_components/connectlife/mappings) for your devices!

## Disable beeping

Some devices will beep on every configuration change. To disable this, go to the
[ConnectLife integration](https://my.home-assistant.io/redirect/integration/?domain=connectlife)
and click "Configure" → "Configure a device" and select the device you want to disable beeping for. 

The option is hidden for devices that report they have no buzzer control, as they ignore it.
If a device keeps rejecting commands with beeping disabled, the integration stops disabling it and creates a repair issue that turns the option off.

## Expose offline state

By default, when a device goes offline all of its entities become unavailable in Home Assistant. If you would
rather keep the entities showing their last known values, go to the
[ConnectLife integration](https://my.home-assistant.io/redirect/integration/?domain=connectlife)
and click "Configure" → "Configure a device", select the device, and enable "Expose offline state".

This adds a `connectivity` binary sensor (a diagnostic entity) reporting whether the device is online, and stops
the device's other entities from going unavailable while it is offline — they keep their last reported values
until the device comes back online.

## Swing mode control

Some devices report more than one property that can drive the climate card's swing mode (for example, both a
multi-position swing angle and a simple on/off swing). The integration normally picks one automatically, but a
few devices advertise a control they don't actually honour — e.g. the swing angle options appear but only make
the unit beep, while the on/off swing is what works.

If the swing control on the climate card doesn't work, go to the
[ConnectLife integration](https://my.home-assistant.io/redirect/integration/?domain=connectlife)
and click "Configure" → "Configure a device", select the device, and set "Swing mode control" to the property
your hardware actually responds to (leave it on "auto" to keep the automatic choice). This option only appears
for devices that expose more than one swing property.

Horizontal swing works the same way: if the left/right positions don't work, set "Horizontal swing mode control"
to `t_left_right` for simple on/off swing.

## Daily energy and water consumption sensors

For supported device types, the integration exposes a **daily energy** sensor (kWh) and, for
wet appliances such as washing machines, a **daily water consumption** sensor (L).
Air conditioners report energy via the cloud `air_duct_energy` endpoint; other appliances
(washing machines, dryers, ovens, …) report energy — and where applicable water —
via the `energyConsumptionCurve` endpoint.

No configuration is needed: these sensors are created automatically for device types whose mapping
opts in (see the `statistics` block in the
[mapping docs](custom_components/connectlife/mappings/README.md#statistics)).
The statistics are fetched from a separate cloud endpoint, polled every 10 minutes, and — unlike
the regular status entities — they stay available even while the appliance is offline.

## Action to set property values on sensors

Entity action `connectlife.set_value` can be used to set values.

> [!WARNING]
> Use with caution, as there is **no** validation if property is writeable or that the value is legal to set.

1. The action can be accessed from [Settings → Tools → Actions](https://my.home-assistant.io/redirect/developer_services/).
2. Search for action name "ConnectLife: Set value"
3. Select entity as target.
4. Enter value
5. Perform action.

It is possible to guard against `set_value` by setting `read_only: true` in the mapping on the sensor, e.g.
```yaml
  - property: f_status 
    sensor:
      read_only: true
```

## Updates

ConnectLife pushes changes to Home Assistant within seconds, including changes made from the ConnectLife app or on
the device, and side effects of commands sent from Home Assistant (e.g. turning on an AC may also change fan mode).
While push updates are connected, the integration also polls the ConnectLife API every 15 minutes as a safety net.

If the push connection is lost, or you turn **Push updates** off in the integration
options, the integration polls every 60 seconds instead, and changes made outside Home Assistant can take up to a
minute to appear. When a command is sent from Home Assistant, the properties in that command are updated in Home
Assistant right away either way.

## Troubleshooting

When reporting an issue with a device, please attach its diagnostics: go to the device page and click **Download
diagnostics** in the Device info card. The file contains the device type and feature code, the raw status values,
which properties are not mapped, what ConnectLife reports about the device (the settings it supports, its firmware
versions, its programs and their options, the faults it can report, its property list and today's hourly energy use),
and the last energy statistics. Device IDs, names and rooms are left out.

### Climate entities

Missing features:
- Setting `target_temperature_high`/`target_temperature_low`

### Heat pump entities
 
Missing features:
- Setting state except to off/one defined state
- Setting `target_temperature_high`/`target_temperature_low`

### Login

There are two ways to sign in:

- **Sign in on the ConnectLife website.** Home Assistant opens the ConnectLife login page, where you can sign in
  with your ConnectLife password or with Google, Apple, Facebook or Microsoft. Home Assistant doesn't store your
  password. This requires
  [My Home Assistant](https://www.home-assistant.io/integrations/my/), which is part of the default configuration.
  So far this has only been tested with accounts in Europe; please report how it works for you elsewhere.
- **Enter username and password** of a ConnectLife account. The password is stored in Home Assistant.

> [!NOTE]
> Users in Russia/CIS who use the ConnectLife.TRIR app must enter username and password and enable the
> "TRIR" option (see https://github.com/oyvindwe/connectlife-ha/issues/267).

Users in China can't sign in using this integration. See also the earlier discussion in
https://github.com/bilan/connectlife-api-connector/issues/25

Each ConnectLife account can only be added once. To change how an existing entry signs in, open it and select
**⋮** → **Reconfigure**.

> [!TIP]
> If website sign-in stops working, switch the entry to username and password: **⋮** → **Reconfigure** →
> **Enter username and password**. Devices and entities are kept. This needs an account with a ConnectLife password,
> not only a Google, Apple, Facebook or Microsoft sign-in.

### Password works in the app but not in Home Assistant

If login fails with "Invalid authentication" and the log shows `Code: 403042 … invalid loginID or password`, although
the same password works in the ConnectLife app, the password may be longer than the app accepts or contain special
characters it doesn't allow. The app may silently cut off or change such a password, so Home Assistant sends a
different one. Set a new, shorter password in the app (e.g. at most 20 characters, with letters, digits and common
special characters) and use that.

### Updated Terms & Conditions

ConnectLife periodically updates their Terms & Conditions. When this happens, the integration may stop working
with errors like `Account Pending Registration` or `Missing required fields for registration`, or devices may
silently become unavailable. Home Assistant shows this as the repair issue
**Accept updated ConnectLife Terms & Conditions**. The integration retries every 15 minutes until the terms are
accepted; select **Submit** in the repair to retry right away.

Accept the new Terms & Conditions in the ConnectLife mobile app:

1. Open the ConnectLife mobile app
2. Go to Settings and **change the app language to English**
3. **Force close the app** (not just background it)
4. **Reopen the app** — the Terms & Conditions acceptance screen should appear
5. **Accept the new Terms & Conditions**
6. In Home Assistant, **reload the ConnectLife integration**
7. You can change the app language back afterward — the acceptance persists

The language change is needed because updated Terms & Conditions are often only available in English initially.
The app skips the acceptance prompt if the translated version for your language doesn't exist yet, but the
backend still requires acceptance.

> [!TIP]
> Reauthenticating on the ConnectLife website (**⋮** → **Reconfigure** → **Sign in on the ConnectLife website**) may
> also fix it.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).
