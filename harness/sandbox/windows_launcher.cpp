#include <windows.h>
#include <sddl.h>
#include <cstdio>
#include <string>

// The supervisor alone owns the Job. Terminating it closes the last Job handle.
static int fail(const char* operation) {
    fprintf(stderr, "%s failed (%lu)\n", operation, GetLastError());
    return static_cast<int>(0xE0000001);
}

static std::wstring quote(const wchar_t* arg) {
    std::wstring result = L"\"";
    size_t slashes = 0;
    for (; *arg; ++arg) {
        if (*arg == L'\\') { ++slashes; continue; }
        result.append(*arg == L'"' ? 2 * slashes + 1 : slashes, L'\\');
        result += *arg;
        slashes = 0;
    }
    return result + std::wstring(2 * slashes, L'\\') + L'"';
}

int wmain(int argc, wchar_t** argv) {
    if (argc < 8) return static_cast<int>(0xE0000001);
    PSID sid = nullptr;
    if (!ConvertStringSidToSidW(argv[1], &sid)) return fail("SID");
    SECURITY_CAPABILITIES caps{};
    caps.AppContainerSid = sid;
    HANDLE job = CreateJobObjectW(nullptr, nullptr);
    if (!job) return fail("CreateJobObject");
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION limits{};
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_ACTIVE_PROCESS |
        JOB_OBJECT_LIMIT_JOB_MEMORY | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    limits.BasicLimitInformation.ActiveProcessLimit = wcstoul(argv[3], nullptr, 10);
    limits.JobMemoryLimit = _wcstoui64(argv[2], nullptr, 10);
    if (!SetInformationJobObject(job, JobObjectExtendedLimitInformation, &limits, sizeof limits))
        return fail("Job limits");
    JOBOBJECT_CPU_RATE_CONTROL_INFORMATION cpu{};
    cpu.ControlFlags = JOB_OBJECT_CPU_RATE_CONTROL_ENABLE | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP;
    cpu.CpuRate = wcstoul(argv[4], nullptr, 10);
    if (!SetInformationJobObject(job, JobObjectCpuRateControlInformation, &cpu, sizeof cpu))
        return fail("Job CPU limit");

    STARTUPINFOEXW si{};
    si.StartupInfo.cb = sizeof si;
    si.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    HANDLE io[] = { GetStdHandle(STD_INPUT_HANDLE), GetStdHandle(STD_OUTPUT_HANDLE),
                    GetStdHandle(STD_ERROR_HANDLE) };
    si.StartupInfo.hStdInput = io[0];
    si.StartupInfo.hStdOutput = io[1];
    si.StartupInfo.hStdError = io[2];
    SIZE_T bytes = 0;
    InitializeProcThreadAttributeList(nullptr, 3, 0, &bytes);
    si.lpAttributeList = static_cast<LPPROC_THREAD_ATTRIBUTE_LIST>(HeapAlloc(GetProcessHeap(), 0, bytes));
    if (!si.lpAttributeList || !InitializeProcThreadAttributeList(si.lpAttributeList, 3, 0, &bytes))
        return fail("Attribute list");
    auto attribute = [&](DWORD_PTR key, void* value, SIZE_T size) {
        return UpdateProcThreadAttribute(si.lpAttributeList, 0, key, value, size, nullptr, nullptr);
    };
    if (!attribute(PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, &caps, sizeof caps) ||
        !attribute(ProcThreadAttributeValue(13, FALSE, TRUE, FALSE), &job, sizeof job) ||
        !attribute(PROC_THREAD_ATTRIBUTE_HANDLE_LIST, io, sizeof io)) return fail("Process attributes");
    std::wstring command;
    for (int i = 7; i < argc; ++i) {
        if (i > 7) command += L' ';
        command += quote(argv[i]);
    }
    HANDLE parent = OpenProcess(SYNCHRONIZE, FALSE, wcstoul(argv[5], nullptr, 10));
    if (!parent) return fail("Controller handle");
    PROCESS_INFORMATION pi{};
    if (!CreateProcessW(argv[7], command.data(), nullptr, nullptr, TRUE,
        EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW, nullptr, argv[6], &si.StartupInfo, &pi))
        return fail("CreateProcessW");
    HANDLE watched[] = {pi.hProcess, parent};
    if (WaitForMultipleObjects(2, watched, FALSE, INFINITE) != WAIT_OBJECT_0) return static_cast<int>(0xE0000001);
    DWORD status;
    if (!GetExitCodeProcess(pi.hProcess, &status)) return fail("Exit code");
    CloseHandle(job);
    ExitProcess(status);
}
