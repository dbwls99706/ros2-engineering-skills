"""The lines in which a process under SROS2 Enforce names its enclave and a refused endpoint.

Shared by the gates that judge an access denial (check_reference_5b_safety.py and
check_generated_sros2.py). Pass the complete output, stdout and stderr: Fast DDS 2.x
(Humble, Jazzy) logs a refusal to stdout, 3.x (Kilted, Lyrical) to stderr. An exit
code, or a word such as "security" or "permission denied", is no evidence: a missing
directory and an unreadable file say the same.

- Fast DDS logs "Error checking creation of local writer (<reason>)", or "local reader",
  in SecurityManager::get_datawriter_sec_attributes and get_datareader_sec_attributes,
  which register_local_writer and register_local_reader call. The permissions word the
  reason "<topic> topic not found in allow rule." or "<topic> topic denied by deny rule."
  for both endpoints, so only the first part tells a publication from a subscription
  (eProsima/Fast-DDS v2.6.12, v2.14.7, v3.2.6 and v3.6.3
  src/cpp/rtps/security/SecurityManager.cpp and
  src/cpp/security/accesscontrol/Permissions.cpp).
- Other reasons decide nothing about the topic: "Not found topic access rule for topic"
  (the governance has no rule), "Grant is not valid at this time", "partition not found".
- rcl logs "Found security directory: <keystore>/enclaves/<enclave>" at INFO for every
  secured process that finds its enclave (ros2/rcl 5.3.13, 9.2.12, 10.1.5 and 10.4.6
  rcl/src/rcl/security.c).
"""

import os
import re

_COLOUR = re.compile(r'\x1b\[[0-9;]*m')
_REFUSED = re.compile(r'Error checking creation of local (writer|reader)\s+'
                      r'\((\S+) topic (?:not found in allow rule|denied by deny rule)\. \(')
_DIRECTORY = re.compile(r'Found security directory: (.+)')


def plain(output):
    """The output without the colour codes Fast DDS puts around the parts of a line."""
    return _COLOUR.sub('', output)


def local_refusal(output, endpoint, dds_topic):
    """The line that refuses this process its local 'writer' or 'reader' on dds_topic, or None."""
    for line in plain(output).splitlines():
        found = _REFUSED.search(line)
        if found and found.groups() == (endpoint, dds_topic):
            return line.strip()
    return None


def security_directories(output):
    """Every enclave directory rcl reports for this process."""
    return {os.path.normpath(path.strip()) for path in _DIRECTORY.findall(plain(output))}
