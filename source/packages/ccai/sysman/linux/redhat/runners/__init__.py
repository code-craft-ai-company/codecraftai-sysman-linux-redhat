# ccai.sysman.linux.redhat.runners
#
# Command runner implementations for the Red Hat Linux system management
# package.  Runners provide a transport-agnostic interface for command
# execution through the ICommandRunner protocol.

from ccai.sysman.linux.redhat.runners.base import ICommandRunner
from ccai.sysman.linux.redhat.runners.local import (
    LOCAL_RUNNER_CAPABILITIES,
    LocalCommandRunner,
    LocalRunnerConfig,
)
from ccai.sysman.linux.redhat.runners.models import (
    ExecutionContext,
    RunResult,
    SSHErrorType,
    SSHReliabilityMetrics,
)
from ccai.sysman.linux.redhat.runners.ssh import (
    SSH_RUNNER_CAPABILITIES,
    SSHCommandRunner,
    SSHRunnerConfig,
)

__all__ = [
    "ExecutionContext",
    "LOCAL_RUNNER_CAPABILITIES",
    "SSH_RUNNER_CAPABILITIES",
    "ICommandRunner",
    "LocalCommandRunner",
    "LocalRunnerConfig",
    "RunResult",
    "SSHCommandRunner",
    "SSHErrorType",
    "SSHReliabilityMetrics",
    "SSHRunnerConfig",
]
