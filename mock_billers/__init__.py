"""The four mock billers, each an HTTP service of its own.

One module per biller, one Dockerfile per biller, one compose service per
biller:

  electroco.py  REST JSON, fast, live inquiry
  aquaco.py     XML over HTTP, slower, refuses anything above the bill
  topupnet.py   REST JSON, answers later through a signed callback
  netco.py      CSV batch file, answered by a result file

Each one does what its in-process counterpart in src/billers does, including the
failure modes the hard cases depend on (slow, refuse, tamper, duplicate
callback), because these services are what the running stack pays through:
docker-compose.yml starts them and sets PAYLINK_BILLER_TRANSPORT=http, so the
adapters in src/billers/remote.py talk to them over HTTP.

The in-process fakes stay where they are. They are the test double the suite
runs against, and the default transport, so nothing about the tests gets slower
or flakier for the sake of a container.
"""
