#!/bin/bash
mkdir -p /logs/verifier
if sort /app/input.txt | cmp -s - /app/output.txt; then echo 1; else echo 0; fi > /logs/verifier/reward.txt
