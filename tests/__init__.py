import os

# Tests never write to the real MongoDB.
os.environ["AR_STORE"] = "off"
