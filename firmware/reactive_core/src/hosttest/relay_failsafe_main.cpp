/*
 * relay_failsafe_main.cpp — stand-alone runner for relay_failsafe_tests.cpp
 * (env:native_relay_failsafe).  env:native_test folds the same suite into its
 * own main and leaves this file out.
 *   pio run -e native_relay_failsafe && .pio/build/native_relay_failsafe/program
 */
#include <cstdio>

int relay_failsafe_tests(int* out_checks);

int main() {
    int checks = 0;
    const int failures = relay_failsafe_tests(&checks);
    if (failures == 0) printf("ALL PASS (%d checks)\n", checks);
    else printf("%d/%d checks FAILED\n", failures, checks);
    return failures ? 1 : 0;
}
