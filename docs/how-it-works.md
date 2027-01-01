# How SAT works

SAT decides how hot the water going to your radiators or floor should be, then tells the boiler. Three parts work together: a heating curve, room feedback and low-load control.

## Heating curve

The heating curve turns the outside temperature into a water temperature: the colder it is outside, the warmer the water. Once it's as warm outside as your target, the curve stays flat.

The **Heating Curve Coefficient** sets how steep the curve is. When it's right for your home, the room temperature stays close to the target with little help from the room feedback. Raise it if the house stays cold on cold days, lower it if it overheats.

SAT uses one curve with a different offset for underfloor heating. You can play with it here (*a* is the coefficient, *b* the room target):

- [Radiators and heat pumps](https://www.desmos.com/calculator/spfvsid4ds)
- [Underfloor heating](https://www.desmos.com/calculator/i7f7uuyaoz)

> [!TIP]
> To show the graph on a dashboard, add an iframe card:
> ```yaml
> type: iframe
> url: https://www.desmos.com/calculator/spfvsid4ds
> allow_open_top_navigation: true
> allow: fullscreen
> aspect_ratio: 130%
> ```

## Room feedback

The curve gets close, and a PID controller does the rest. It compares the room temperature with the target and raises or lowers the water temperature until they match.

A PID controller needs three settings, called gains. With **Automatic Gains** (on by default), SAT sets them for you:

- The **Adaptive** controller (default) tunes them while it runs.
- The **Classic** and **Improved** controllers make them follow the heating curve, so they get stronger as it gets colder outside.

You can also turn Automatic Gains off and enter your own values in [Options](options.md#general). Only worth it if you know PID tuning.

The integral part of the PID learns how far the heating curve is off. It changes in three cases:

- A valve is open and the room is within 0.1 °C of its target.
- A valve is open and the room has stayed more than 0.1 °C below target for 45 minutes without warming by one sensor step. It then learns at the same rate as at 0.1 °C below target.
- Every valve is closed and the rooms sit above target, by a median of at most 0.2 °C. The main thermostat's own room doesn't count, but it stops this while it is below target, and a room still cooling to a lowered target counts as on target. Without rooms, the main thermostat's room decides. The integral can only fall here.

It holds for 30 minutes after a target change, while the boiler heats hot water, and while SAT or every thermostat is off. It doesn't rise while the requested setpoint is at the maximum setpoint, since the boiler can't deliver more. A room that warms more slowly than one sensor step in 45 minutes, such as one with slow underfloor heating, counts as stuck, so the integral learns during its warm-up.

A room thermostat with a `tolerance` attribute, such as Better Thermostat, stops heating at target and starts again only below target minus the tolerance. SAT counts a room inside that band as on target, and a colder room only by how far it is below the band. A room above target keeps its full error. The main thermostat's room has no band.

A room's radiator takes a while to warm it back up, so a room below target only raises the integral after it has stayed there for 45 minutes. A shorter dip is a normal heating cycle. The proportional part still reacts right away.

When every valve is closed, a room that went over target within 90 minutes of heating counts as a sign that the flow was too warm, however far over target it went. It pulls the integral down at the same capped rate, unless another room is still below its band. An overshoot without recent heating still counts as sun or cooking.

If the integral rose by 5 °C while a heating room stayed below target for 3 hours without warming by 0.1 °C, SAT marks the room as unresponsive. Until the room reaches its band, its target changes, its thermostat goes off or unavailable, or 12 hours pass, it counts as on target and doesn't raise the flow for the whole house. The SAT climate lists it in `unresponsive_rooms`, and a repair asks you to check its valve, thermostat and radiator.

With several rooms, the [Heating Mode](options.md#general) decides which rooms SAT listens to.

## Heating curve advice

The **Heating curve recommendation** sensor suggests a coefficient. In the evening and at night, while the boiler heats and the room holds its target, SAT records how much the integral adds to the curve.

- A recommendation needs 5 days with at least an hour of samples, out of the last 28.
- When fewer than two in three days agree, it says to hold.
- High confidence needs 10 days, with 8 in 10 agreeing. Mild weather never gets more than low confidence.
- The days still count after you change the coefficient. SAT waits 3 hours before it records again.

The `sat.clear_curve_advisor` action starts over.

## Room balance

With rooms added, every room and the main thermostat get a **Room balance** sensor. It compares the rooms over the last 14 days and needs 5 days with about an hour of heating each, for at least two rooms.

| State | Meaning |
|---|---|
| Balanced | The room keeps up with the others |
| Undersupplied | At least two of these: it stays 0.5 °C or more short, it needs clearly more flow than the others, or it warms up much more slowly. One is enough when its valve is at least 90% open |
| Oversupplied | Another room is undersupplied, while this one warms up much faster or keeps its valve at most 30% open |
| Sensor mismatch | It stays 0.5 °C or more short, but its thermostat rarely asks for heat |
| Device fault | Its valve reports an alarm |
| Insufficient data | Not enough days yet |

A room inside its thermostat's tolerance isn't short. Undersupplied, sensor mismatch and device fault also raise a repair. Valve positions only count when the room's climate reports `current_valve_position`.

The sensors only report. They don't change how SAT heats.

## Preheating

SAT times every recovery of 1 °C or more, from the moment a room falls behind until it's back at its target. After 3 recoveries at similar outside temperatures, the **Preheat rate** sensor shows how many degrees per hour the room gains.

The **SAT Adaptive Preheat** blueprint uses that to have a room warm at a set time or at the start of a calendar event:

[![Import the blueprint.](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fbellini666%2FSAT%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fsat%2Fadaptive_preheat.yaml)

It uses the fallback rate you set until SAT has learned one. With a weather entity among the outside sensors, it uses the temperature forecast for that time. It never lowers the target of the thermostat it preheats, but a preset that is synchronized with the rooms sets their targets too. If you lower the target between the start and the ready time, it raises it again within 5 minutes.

The lead time is that of the thermostat it preheats. A room that takes longer than the main thermostat needs its own automation, with the room selected.

For your own automations, the `sat.estimate_preheat` action returns the lead time and the start time.

## Low-load control

Every boiler has a lowest power. On mild days the house needs less heat than that, so the boiler overheats the water, shuts off, and starts again a few minutes later. This short-cycling wastes gas and wears out the boiler.

When the water temperature SAT wants is below what the boiler can hold, it switches to planned cycles (Pulse Width Modulation, or PWM): it runs the boiler at a low water temperature for part of each cycle, then lets it rest. The share of time on follows how much heat the house needs. With Automatic duty cycle on (the default), a cycle is an hour divided by the [cycles per hour](options.md#system-configuration), so 15 minutes at 4 per hour.

The low water temperature it runs at is the **overshoot protection value**, which [calibration](#calibration) measures.

In cold weather, the lowest power can be too little to reach that value, and the water stays below the temperature SAT wants even with the burner always on. After 5 minutes of that, SAT lets the boiler raise its power until the lowest power is enough again or the burn ends, then goes back to cycles. If hot water interrupted it, the next burn only needs 1 minute instead of 5. The `saturation_modulation_active` attribute of the thermostat shows when this happens. It needs a boiler whose power SAT can limit, and doesn't apply with a dynamic minimum setpoint or Force Pulse Width Modulation.

The on/off thermostat (switch, valve or input_boolean) always works this way, since it can't set a water temperature.

## Calibration

The overshoot protection value is the water temperature your boiler settles at when it runs at its lowest power. SAT measures it like this:

1. It sets the boiler to its lowest power and asks for 62 °C (radiators), 45 °C (underfloor) or 40 °C (heat pump), capped at your maximum setpoint.
2. It sets your radiator and room thermostats to heat, so the water has somewhere to go.
3. It waits for the water temperature to stop changing, and saves that as the value.
4. It puts your thermostats back the way they were and resumes normal control.

It waits up to 10 minutes for the burner to light and up to 40 minutes for the water temperature to settle. Both can be changed in the [advanced options](options.md#advanced). If calibration fails, SAT tells you why and, on a timeout, the highest temperature it reached.

Run it during setup, or any time with the **Calibrate overshoot protection** button. If it keeps failing, [this discussion](https://github.com/Alexwijn/SAT/discussions/36) explains how to find the value by hand.

## When something goes wrong

With an OpenTherm Gateway, SAT gives control back to the thermostat wired to it when:

- SAT is turned off, the integration is unloaded or Home Assistant stops
- A sensor SAT needs has been missing for 10 minutes

It takes control again once everything is back.

## Further reading

[This discussion post](https://github.com/Alexwijn/SAT/discussions/40) by critictidier looks at SAT in depth, with real observations.

---

Back: [Options](options.md) · See also: [Setup](setup.md)
