// Whether the process that started this one is still there.
//
// On macOS and Linux an orphan is handed to process 1, so its parent id
// changes, and that is the test. On Windows the parent id never changes, so
// the parent itself is asked for: signal 0 sends nothing and only says whether
// the process exists. The Windows half is written from Node's documentation
// and has not been run by us on a Windows machine.

export const alive = (pid) => {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code === 'EPERM';
  }
};

const STARTED_BY = process.ppid;

export function parentGone({
  platform = process.platform, ppid = process.ppid, startedBy = STARTED_BY, isAlive = alive,
} = {}) {
  if (platform !== 'win32') return ppid === 1;
  return !isAlive(startedBy);
}
