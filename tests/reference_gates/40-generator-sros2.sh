# shellcheck shell=bash
# Generator: SROS2 enclaves of a generated --sros2 package under Enforce
# (tests/check_generated_sros2.py). It creates nodes, so the library records it
# EXCLUDED on Rolling; the static enclave and README checks run in the pytest
# suite on every Python. No inherited enclave override reaches the gate.
gate_or_skip sros2-enclave-runtime node 240 env -u ROS_SECURITY_ENCLAVE_OVERRIDE python3 tests/check_generated_sros2.py
