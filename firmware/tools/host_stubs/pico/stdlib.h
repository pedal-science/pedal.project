#ifndef HOST_TEST_PICO_STDLIB_H
#define HOST_TEST_PICO_STDLIB_H

#include <stdbool.h>
#include <stdint.h>

#define GPIO_IN 0
#define GPIO_OUT 1

void gpio_init(unsigned gpio);
void gpio_set_dir(unsigned gpio, bool out);
void gpio_pull_up(unsigned gpio);
bool gpio_get(unsigned gpio);
void gpio_put(unsigned gpio, bool value);
void sleep_ms(uint32_t ms);
uint64_t time_us_64(void);

#endif
