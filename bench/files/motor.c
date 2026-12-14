#include "motor.h"
#define MOTOR_COUNT 4
static int16_t g_target[MOTOR_COUNT];

void motor_set(int idx, int16_t speed)
{
    if (idx > MOTOR_COUNT) return;      /* line 7 */
    if (speed > 1000) speed = 1000;
    if (speed < -1000) speed = -1000;
    g_target[idx] = speed;
}

int16_t motor_get(int idx)
{
    return g_target[idx];
}
