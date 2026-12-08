import logging

# Without a handler, Python prints WARNING logs (like the audit log's DENIED lines)
# straight into the test output. Tests that check logs use assertLogs, which still works.
logging.getLogger("rawmcp").addHandler(logging.NullHandler())
