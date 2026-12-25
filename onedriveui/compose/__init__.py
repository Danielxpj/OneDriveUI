"""The wiring of one account's engine, split out of :mod:`onedriveui.app`.

    ``compose.service_manager``  ``platform/systemd.py`` as the object rc expects.
    ``compose.projections``      Config sections as the values services take.
    ``compose.jobs``             What the Supervisor's scheduled jobs run.
    ``compose.ipc_bridge``       The process-wide Nautilus server and its routing.
    ``compose.engine``           ``Engine``: one account's services, up and down.
    ``compose.build``            ``build_engine``: makes them, in order.
    ``compose.first_run``        The setup wizard, when there is no account yet.

Only :mod:`onedriveui.app` imports this package, and nothing here imports it
back. Application lifetime and windows stay there. This file imports nothing, so
reaching one module never pays for the others.
"""
