import sys
print("about to fail")
sys.exit(int(sys.argv[1]) if len(sys.argv) > 1 else 3)
