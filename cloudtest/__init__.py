"""Stress tests for homie on a real (or simulated) network of GPU machines.

    python -m cloudtest run --provider local      # free: local Docker workers, CPU
    python -m cloudtest run --provider lambda     # rents Lambda Cloud GPUs (LAMBDA_API_KEY)
    python -m cloudtest cleanup                   # terminate anything left running

See cloudtest/README.md.
"""
