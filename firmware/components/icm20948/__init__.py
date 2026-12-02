"""ESPHome external component for the InvenSense ICM-20948 9-DOF IMU over I2C.

Bench-stage surface: the component configures the accelerometer, gyroscope and
the on-chip AK09916 magnetometer, then logs one coherent 9-axis sample per
`update_interval`. The publishing surface (heading, tilt, vibration features)
is tracked in `plans/motion-imu-plan.md`.
"""

import esphome.codegen as cg
import esphome.config_validation as cv
from esphome.components import i2c
from esphome.const import CONF_ID
from esphome.types import ConfigType

DEPENDENCIES = ['i2c']

icm20948_ns = cg.esphome_ns.namespace('icm20948')
ICM20948Component = icm20948_ns.class_('ICM20948Component', cg.PollingComponent, i2c.I2CDevice)

CONFIG_SCHEMA = (
    cv.Schema({cv.GenerateID(): cv.declare_id(ICM20948Component)})
    .extend(cv.polling_component_schema('1s'))
    .extend(i2c.i2c_device_schema(0x69))
)


async def to_code(config: ConfigType) -> None:
    """Generate the C++ that instantiates and registers the component.

    Args:
        config: The validated `icm20948:` YAML block.
    """
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)
    await i2c.register_i2c_device(var, config)
