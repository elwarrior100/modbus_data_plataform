"""O modo variável (operating.py, ADR-027 passo 2b): carga por turno, ambiente, física que segue a carga, sobressaltos."""
import statistics
from datetime import datetime, timezone

import pytest

from ot_simulator import operating as op
from ot_simulator.clock import FakeClock
from ot_simulator.main import build_parser
from ot_simulator.model import Plant
from ot_simulator.plan import load_plan
from ot_simulator.spec import AMBIENT, CHILLER, DEVICES, MOTOR, PUMP, STATE

MONDAY = datetime(2026, 1, 5, 6, 0, tzinfo=timezone.utc).timestamp()     # inverno: Lisboa = UTC


def variable_plant(seed=27, start=MONDAY):
    clock = FakeClock(start_time=start)
    return Plant(DEVICES, clock, seed=seed, plan=load_plan("builtin"), variable=True), clock


def run(plant, clock, seconds, step=30.0, each=None):
    for _ in range(int(seconds / step)):
        clock.advance(step)
        plant.step()
        if each:
            each()


@pytest.mark.parametrize("spec", DEVICES, ids=lambda s: s.name)
def test_at_full_load_and_25_degrees_the_targets_are_the_nominal_values(spec):
    # os nominais do spec.py continuam a querer dizer "carga 1 a 25 °C": a documentação e o modo estável não mentem
    for name, value in op.targets(spec.name, 1.0, AMBIENT).items():
        assert value == pytest.approx(spec.signal(name).nominal), name
    true = {s.name: s.nominal for s in spec.signals}
    if (spec.name, "power_kw") in op.DERIVED and spec is not CHILLER:
        steady = {"PUMP-01": 220 * 2.7 / 36 / 0.65, "MOTOR-01": 180 * 1480 * 2 * 3.141592653589793 / 60 / 1000 / 0.93}
        assert op.DERIVED[(spec.name, "power_kw")](true, 1.0, AMBIENT) == pytest.approx(steady[spec.name])
    if spec is CHILLER:
        assert op.DERIVED[(spec.name, "power_kw")](true, 1.0, AMBIENT) == pytest.approx(103 * 4.19 * 5 / 3.6 / 5.0)


def test_efficiency_curves_peak_where_they_should():
    assert max((op.pump_efficiency(x / 100), x) for x in range(55, 101))[1] == 85        # melhor ponto da bomba
    assert op.motor_efficiency(0.5) < op.motor_efficiency(0.8) < op.motor_efficiency(1.0) == pytest.approx(0.93)
    assert op.chiller_cop(5.0, 15.0) > op.chiller_cop(5.0, 25.0)                         # com frio lá fora, melhor COP


def test_load_changes_by_shift_stays_in_range_and_is_lower_at_weekends():
    plant, clock = variable_plant()
    pump = plant.devices[PUMP.unit_id]
    seen = []
    run(plant, clock, 14 * 86400, each=lambda: seen.append((clock.time(), pump.operating_point["load"])))
    loads = [x for _, x in seen]
    assert op.LOAD_MIN <= min(loads) and max(loads) <= op.LOAD_MAX
    assert max(loads) - min(loads) > 0.25                              # muda mesmo
    weekday = [x for t, x in seen if datetime.fromtimestamp(t, timezone.utc).weekday() < 5]
    weekend = [x for t, x in seen if datetime.fromtimestamp(t, timezone.utc).weekday() >= 5]
    assert statistics.mean(weekend) < statistics.mean(weekday) - 0.05


def test_ambient_is_colder_in_january_than_in_may_and_shared_by_the_assets():
    plant, clock = variable_plant()
    run(plant, clock, 86400)
    january = plant.devices[PUMP.unit_id].operating_point["ambient"]
    assert plant.devices[MOTOR.unit_id].operating_point["ambient"] == january
    may, may_clock = variable_plant(start=datetime(2026, 5, 15, 6, tzinfo=timezone.utc).timestamp())
    run(may, may_clock, 86400)
    assert 5 < january < 18 and may.devices[PUMP.unit_id].operating_point["ambient"] > january


def test_the_kpis_vary_day_to_day_but_stay_physical():
    """O motivo do passo 2b: no modo estável o rendimento diário da bomba variava na 4.ª casa decimal."""
    plant, clock = variable_plant()
    days: dict[int, dict[str, list[float]]] = {}

    def collect():
        d = int((clock.time() - MONDAY) // 86400)
        for dev in plant.devices.values():
            v = dev.values
            if dev.state != dev.spec.run_state:
                continue
            if dev.spec is PUMP:
                useful = v["flow_rate"] * (v["outlet_pressure"] - v["inlet_pressure"]) / 36
            elif dev.spec is MOTOR:
                useful = v["torque"] * v["speed_rpm"] * 2 * 3.14159265 / 60 / 1000
            else:
                useful = v["chw_flow"] * 4.19 * (v["inlet_temp"] - v["outlet_temp"]) / 3.6
            acc = days.setdefault(d, {}).setdefault(dev.spec.name, [0.0, 0.0])
            acc[0] += useful
            acc[1] += v["power_kw"]

    run(plant, clock, 14 * 86400, each=collect)
    for name, low, high in (("PUMP-01", 0.55, 0.70), ("MOTOR-01", 0.80, 0.95), ("CHILLER-01", 4.0, 6.5)):
        kpi = [days[d][name][0] / days[d][name][1] for d in days if name in days[d]]
        assert low < min(kpi) and max(kpi) < high, name
        assert statistics.pstdev(kpi) > 0.005 * statistics.mean(kpi), name    # ≥ 0,5 % de um dia para o outro


def test_benign_bumps_raise_vibration_without_alarm_or_fault():
    plant, clock = variable_plant()
    pump = plant.devices[PUMP.unit_id]
    vib, alarms = [], []
    run(plant, clock, 10 * 86400, each=lambda: (vib.append(pump.values["vibration_rms"]), alarms.append(pump.coils[0])))
    assert max(vib) > 3.5                                  # houve sobressaltos (≈ 5 em 10 dias)
    assert max(vib) < PUMP.alarm_rules[0].off              # nunca perto do alarme
    assert pump.state != STATE["FAULT"] or not any(alarms[-10:])


def test_a_start_shakes_a_little_more_for_a_few_minutes():
    plant, clock = variable_plant()
    motor = plant.devices[MOTOR.unit_id]
    run(plant, clock, 3600)
    plant.engine.activate("MOTOR-01", "trip", duration=600)
    run(plant, clock, 605, step=1.0)                       # parou; volta a arrancar aos 600 s
    early = []
    run(plant, clock, 60, step=1.0, each=lambda: early.append(motor.values["vibration_rms"]))
    late = []
    run(plant, clock, 1800, step=5.0)
    run(plant, clock, 60, step=1.0, each=lambda: late.append(motor.values["vibration_rms"]))
    assert statistics.mean(early) > statistics.mean(late) * 1.2


def test_stopped_temperatures_cool_to_the_ambient_of_the_moment():
    plant, clock = variable_plant()
    run(plant, clock, 3600)
    plant.engine.activate("PUMP-01", "planned_stop", duration=6 * 3600)
    run(plant, clock, 4 * 3600, step=10.0)
    pump = plant.devices[PUMP.unit_id]
    assert abs(pump.values["bearing_temp"] - pump.operating_point["ambient"]) < 2.0


def test_drift_shape_makes_the_ramp_accelerate():
    plant, clock = variable_plant()
    run(plant, clock, 600)
    base = plant.devices[PUMP.unit_id].values["vibration_rms"]
    plant.engine.activate("PUMP-01", "drift", duration=4000, params={"shape": 3})
    run(plant, clock, 2000, step=5.0)                      # meio da rampa: 0,5³ × 25 ≈ 3 mm/s (linear seria 12,5)
    middle = plant.devices[PUMP.unit_id].values["vibration_rms"] - base
    assert 1.0 < middle < 6.0
    run(plant, clock, 2100, step=5.0)
    assert plant.devices[PUMP.unit_id].state == STATE["FAULT"]   # chega à falha no fim da rampa, como o linear


def test_drift_shape_must_be_positive():
    from ot_simulator.scenarios import ScenarioError
    plant, _ = variable_plant()
    with pytest.raises(ScenarioError):
        plant.engine.activate("PUMP-01", "drift", duration=100, params={"shape": 0})


def test_same_seed_same_plant():
    a, ca = variable_plant(seed=5)
    b, cb = variable_plant(seed=5)
    run(a, ca, 2 * 86400)
    run(b, cb, 2 * 86400)
    assert a.snapshot() == b.snapshot()


def test_the_command_line_runs_steady_unless_variable():
    assert build_parser().parse_args([]).variable is False
    assert build_parser().parse_args(["--variable"]).variable is True
