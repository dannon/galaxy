"""Dynamic destination rules for the Tapis runner.

Galaxy searches the *submodules* of a destination's ``rules_module`` for the rule
function, so this has to be a package; the rules live in :mod:`.tapis`.
"""
