"""Release status of the ROS 2 distributions the references cover.

Snapshot of ros/rosdistro `index-v4.yaml` at 8bb5ae4eda364857d27cd0d1715a708db65c7477
(`distribution_status`: humble L57, jazzy L87, kilted L93, lyrical L111, rolling L129).
Tests use it to check that references never present an end-of-life distribution as
current or recommended and never drop a supported one from a "current" list.
"""

STATUS = {
    'humble': 'active',
    'jazzy': 'active',
    'kilted': 'end-of-life',
    'lyrical': 'active',
    'rolling': 'rolling',
}
DISTROS = tuple(STATUS)
END_OF_LIFE = frozenset(name for name, status in STATUS.items() if status == 'end-of-life')
SUPPORTED = frozenset(name for name, status in STATUS.items() if status in ('active', 'rolling'))
