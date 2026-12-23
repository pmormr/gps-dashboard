"""Weather-map subsystem: capture-while-online, play-offline layer archives.

Every layer is an entry in ``weather/registry.py``; radar is layer one. The
pipeline is pure helpers here plus a thin ``tools/fetch_weather.py`` CLI,
mirroring the ``radio/`` split — the geometry, mosaic, GRIB decode, warp and
retention logic are clockless and table-tested; only the source drivers, the
archive writer and the alert store touch the network and filesystem.
"""
