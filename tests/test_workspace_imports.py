"""The import-name check beside what Python does with the same package (scripts/workspace_checks.py).

Which file an import reads, which modules a package has, and which of those that are not in the sources its
build makes. Where the sources alone decide, Python runs the import itself in a process of its own. No build
is run here: what each build file makes is written after the documentation or the source of the tool it calls.
"""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import workspace_checks as checks  # noqa: E402

MANIFEST = '<?xml version="1.0"?>\n<package format="3">\n  <name>demo</name>\n</package>\n'
SETUP = "from setuptools import find_packages, setup\nsetup(name='demo', version='1', {})\n"
FIND, LIST = "packages=find_packages()", "packages=['demo']"
CMAKE = ("cmake_minimum_required(VERSION 3.8)\nproject(demo)\nfind_package(ament_cmake_python REQUIRED)\n"
         "ament_python_install_package(${{PROJECT_NAME}})\n{}\nament_package()\n")
RUN = """
import importlib, json, sys
sys.dont_write_bytecode = True
sys.path[:0] = json.loads(sys.argv[2])
try:
    importlib.import_module(sys.argv[1])
    print("ok")
except ImportError as error:
    print(type(error).__name__)
"""


def write(root, files, setup=SETUP.format(FIND), cmake=None):
    """The package demo below *root*, with *files* and its build files."""
    package = root / "demo"
    texts = {"package.xml": MANIFEST, "demo/__init__.py": "", **files}
    texts.update({name: text for name, text in (("setup.py", setup), ("CMakeLists.txt", cmake)) if text is not None})
    for name, text in texts.items():
        (package / name).parent.mkdir(parents=True, exist_ok=True)
        (package / name).write_text(text)
    return package


def python(package, module="demo.driver", paths=("",)):
    """What Python says to the import of *module* from the source tree: "ok" or the class of the error."""
    run = subprocess.run([sys.executable, "-I", "-c", RUN, module, json.dumps([str(package / path) for path in paths])],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    return run.stdout.strip()


def said(root):
    issues, _skipped, _packages = checks.check_workspace(root)
    return [issue for issue in issues if issue["check"] == "import-name"]


@pytest.fixture(autouse=True)
def nothing_installed(monkeypatch):
    for name in ("AMENT_PREFIX_PATH", "PYTHONPATH"):
        monkeypatch.delenv(name, raising=False)


class TestPackageBesideAModuleOfTheSameName:
    """demo/protocol.py and demo/protocol/__init__.py: the package is looked up first."""

    PAIR = {"demo/protocol.py": "FromFile = 1\n", "demo/protocol/__init__.py": "FromPackage = 1\n"}

    @pytest.mark.parametrize("builds", [
        pytest.param({}, id="found"), pytest.param({"setup": None}, id="no-build-file"),
        pytest.param({"setup": None, "cmake": CMAKE.format("")}, id="cmake"),
        pytest.param({"setup": SETUP.format("packages=['demo', 'demo.protocol']")}, id="listed")])
    @pytest.mark.parametrize("module", ["demo.protocol", ".protocol"])
    @pytest.mark.parametrize("name", ["FromPackage", "FromFile"])
    def test_the_check_reads_the_file_python_reads(self, tmp_path, builds, module, name):
        package = write(tmp_path, {**self.PAIR, "demo/driver.py": f"from {module} import {name}\n"}, **builds)
        result = python(package)
        assert result == ("ok" if name == "FromPackage" else "ImportError")
        messages = [issue["message"] for issue in said(tmp_path)]
        assert len(messages) == (result != "ok"), messages
        assert all("protocol/__init__.py defines no `FromFile`" in message for message in messages)

    @pytest.mark.parametrize("name,reported", [("FromPackage", False), ("FromFile", False), ("Neither", True)])
    def test_a_package_the_build_leaves_out_leaves_the_choice_open(self, tmp_path, name, reported):
        # The installed copy has protocol.py only; the source tree and a symlink install give the package.
        write(tmp_path, {**self.PAIR, "demo/driver.py": f"from .protocol import {name}\n"}, setup=SETUP.format(LIST))
        messages = [issue["message"] for issue in said(tmp_path)]
        assert len(messages) == reported
        assert all("protocol/__init__.py and protocol.py define no `Neither`" in message for message in messages)

    @pytest.mark.parametrize("beside", ["demo/protocol/notes.txt", "demo/protocol/__init__.pyi"])
    @pytest.mark.parametrize("name", ["FromFile", "FromPackage"])
    def test_a_directory_without_an_init_does_not_win(self, tmp_path, beside, name):
        package = write(tmp_path, {"demo/protocol.py": "FromFile = 1\n", beside: "",
                                   "demo/driver.py": f"from demo.protocol import {name}\n"})
        assert len(said(tmp_path)) == (python(package) != "ok") == (name == "FromPackage")

    @pytest.mark.parametrize("name", ["FromPackage", "FromFile"])
    def test_an_installed_package_is_read_the_same_way(self, tmp_path, monkeypatch, name):
        site = tmp_path / "opt" / "lib" / "python3.12" / "site-packages"
        for relative, text in {"other/__init__.py": "", "other/protocol.py": "FromFile = 1\n",
                               "other/protocol/__init__.py": "FromPackage = 1\n"}.items():
            (site / relative).parent.mkdir(parents=True, exist_ok=True)
            (site / relative).write_text(text)
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(tmp_path / "opt"))
        package = write(tmp_path / "ws", {"demo/driver.py": f"from other.protocol import {name}\n"})
        assert (python(package, paths=("", str(site))) == "ok") == (name == "FromPackage")
        assert [issue["severity"] for issue in said(tmp_path / "ws")] == ["warning"] * (name == "FromFile")

    def test_the_workspace_still_answers_before_an_installed_copy(self, tmp_path, monkeypatch):
        site = tmp_path / "opt" / "lib" / "python3.12" / "site-packages" / "demo" / "protocol"
        site.mkdir(parents=True)
        (site.parent / "__init__.py").write_text("")
        (site / "__init__.py").write_text("Installed = 1\n")
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(tmp_path / "opt"))
        write(tmp_path / "ws", {**self.PAIR, "demo/driver.py": "from demo.protocol import FromPackage, Installed\n"})
        issue, = said(tmp_path / "ws")
        assert issue["severity"] == "error" and "`Installed`" in issue["message"]

    def test_the_same_module_in_two_packages_is_not_judged(self, tmp_path):
        write(tmp_path / "a", {**self.PAIR, "demo/driver.py": "from demo.protocol import Neither\n"})
        write(tmp_path / "b", self.PAIR)
        assert said(tmp_path) == []

    def test_a_console_script_is_looked_up_in_the_package(self, tmp_path):
        entry = FIND + ", entry_points={'console_scripts': ['go = demo.node:main']}"
        write(tmp_path / "good", {"demo/node.py": "", "demo/node/__init__.py": "def main():\n    pass\n"},
              setup=SETUP.format(entry))
        write(tmp_path / "bad", {"demo/node/__init__.py": "", "demo/node.py": "def main():\n    pass\n"},
              setup=SETUP.format(entry))
        issue, = [issue for issue in checks.check_workspace(tmp_path)[0] if issue["check"] == "entry-point"]
        assert issue["file"].startswith("bad/") and "demo/node/__init__.py defines no 'main'" in issue["message"]

    def test_a_console_script_is_looked_up_in_the_file_that_is_installed(self, tmp_path):
        # packages=['demo'] leaves demo/node/ out: the installed package has node.py only.
        entry = LIST + ", entry_points={'console_scripts': ['go = demo.node:main']}"
        write(tmp_path / "good", {"demo/node/__init__.py": "", "demo/node.py": "def main():\n    pass\n"},
              setup=SETUP.format(entry))
        write(tmp_path / "bad", {"demo/node.py": "", "demo/node/__init__.py": "def main():\n    pass\n"},
              setup=SETUP.format(entry))
        issue, = [issue for issue in checks.check_workspace(tmp_path)[0] if issue["check"] == "entry-point"]
        assert issue["file"].startswith("bad/") and "demo/node.py defines no 'main'" in issue["message"]

    def test_a_file_beside_a_directory_is_not_the_package_of_a_relative_import(self, tmp_path):
        # ns.py is no part of the package that `from . import other` names inside ns/.
        package = write(tmp_path, {"ns.py": "x = 1\n", "ns/other.py": "", "ns/user.py": "from . import other\n"})
        found, = checks.find_packages(tmp_path)
        user = package / "ns" / "user.py"
        node = checks._parse(user.read_text()).body[0]
        assert checks._find_import_targets(found, user, node) == [package / "ns" / "other.py"]
        assert checks._imported_file(found, user, node) == (True, None)
        assert said(tmp_path) == []


class TestDataFileWithTheNameOfAModule:
    IMPORTS = "from demo import protocol\n", "from demo.protocol import FromFile\n", "from .protocol import FromFile\n"

    @pytest.mark.parametrize("importer", IMPORTS)
    @pytest.mark.parametrize("name", [
        "protocol.yaml", "protocol.json", "protocol.md", "protocol.txt", "protocol.urdf", "protocol.srdf",
        "protocol.pdf", "protocol.bin", "protocol.yaml.in", "protocol.launch.xml", "protocol.csv", "protocol.cfg",
        "protocol"])
    def test_it_does_not_hide_that_the_module_is_missing(self, tmp_path, importer, name):
        package = write(tmp_path, {"demo/driver.py": importer, f"demo/{name}": ""})
        assert python(package) in ("ImportError", "ModuleNotFoundError")
        assert len(said(tmp_path)) == 1

    @pytest.mark.parametrize("importer", IMPORTS)
    @pytest.mark.parametrize("name", [
        "protocol.so", "protocol.cpython-312-x86_64-linux-gnu.so", "protocol.abi3.so", "protocol.cp312-win_amd64.pyd",
        "protocol.pyc", "protocol.pyi", "protocol.pyx", "protocol.cpp", "protocol.py.in", "protocol.py.em",
        "protocol/data.yaml"])
    def test_what_may_be_or_become_a_module_is_left_open(self, tmp_path, importer, name):
        write(tmp_path, {"demo/driver.py": importer, f"demo/{name}": ""})
        assert said(tmp_path) == []


def by(setup=None, *, listed=LIST, head="", **files):
    """A package whose setup.py has *head* above setup() and *setup* in it."""
    return {"setup": f"{head}\n" + SETUP.format(f"{listed}, {setup}" if setup else listed),
            "files": {name.replace("__", "/", 1).replace("_dot_", "."): text for name, text in files.items()}}


def cmake(text, **files):
    return {"setup": None, "cmake": CMAKE.format(text), "files": files}


# generate_parameter_library: generate_parameter_library_py/setup_helper.py and its example packages.
GPL = "from generate_parameter_library_py.setup_helper import {0}\n"
EXTENSION = "from setuptools import Extension\n"
# what the build files say -> the module they make in the package demo
MADE = {
    "parameter-command": ("limits", by("cmdclass=parameter_cmdclass('limits', 'demo/parameters.yaml')",
                                       head=GPL.format("parameter_cmdclass"))),
    "parameter-module": ("limits", by(head=GPL.format("generate_parameter_module")
                                      + "generate_parameter_module('limits', 'demo/limits.yaml')")),
    "parameter-cmake": ("limits", cmake("generate_parameter_module(limits demo/limits.yaml)")),
    "extension": ("_core", by("ext_modules=[Extension('demo._core', ['src/core.cpp'])]", head=EXTENSION)),
    "extension-by-name": ("_core", by("ext_modules=[Extension(name='demo._core', sources=[])]", head=EXTENSION)),
    "extension-joined": ("_core", by("ext_modules=[Extension(NAME + '._core', [])]", head=EXTENSION + "NAME = 'demo'")),
    "extension-computed": ("_core", by("ext_modules=[Extension(name(), [])]", head=EXTENSION)),
    "pybind11-extension": ("_core", by("ext_modules=[Pybind11Extension('demo._core', [])]",
                                       head="from pybind11.setup_helpers import Pybind11Extension")),
    "scm-setup": ("_version", by("use_scm_version={'write_to': 'demo/_version.py'}")),
    "scm-pyproject": ("_version", {**by(), "files": {
        "pyproject.toml": '[tool.setuptools_scm]\nversion_file = "demo/_version.py"\n'}}),
    "written-by-setup": ("_version", by(head="import os\nwith open(os.path.join('demo', '_version.py'), 'w') as f:\n"
                                             "    f.write('version = 1')")),
    "own-command": ("tables", by("cmdclass={'build_py': Build}", head="from tools import Build")),
    "own-command-in-cfg": ("tables", {**by(), "files": {
        "setup.cfg": "[options]\ncmdclass =\n    build_py = tools.Build\n"}}),
    "other-directory": ("sub", by("package_dir={'demo.sub': 'elsewhere'}", listed="packages=['demo', 'demo.sub']")),
    "keywords-not-shown": ("tables", by("**options")),
    "pybind11": ("_core", cmake("pybind11_add_module(_core src/core.cpp)")),
    "pybind11-project": ("demo_core", cmake("pybind11_add_module(${PROJECT_NAME}_core src/core.cpp)")),
    "pybind11-computed": ("_core", cmake("foreach(m _core)\n  pybind11_add_module(${m} src/core.cpp)\nendforeach()")),
    "pybind11-in-src": ("_core", cmake("add_subdirectory(src)", **{
        "src/CMakeLists.txt": "pybind11_add_module(_core core.cpp)\n"})),
    "pybind11-included": ("_core", cmake("include(${CMAKE_CURRENT_SOURCE_DIR}/cmake/python.cmake)", **{
        "cmake/python.cmake": "pybind11_add_module(_core core.cpp)\n"})),
    "find-python": ("_core", cmake("Python3_add_library(_core MODULE core.cpp)")),
    "library-without-prefix": ("_core", cmake(
        "add_library(bridge SHARED core.cpp)\n"
        "set_target_properties(bridge PROPERTIES PREFIX \"\" OUTPUT_NAME \"_core\")")),
    "library-in-the-package": ("_core", cmake(
        "add_library(_core MODULE core.cpp)\n"
        "install(TARGETS _core LIBRARY DESTINATION \"${PYTHON_INSTALL_DIR}/${PROJECT_NAME}\")")),
    "configured": ("build_info", cmake(
        "configure_file(src/info.in ${CMAKE_CURRENT_BINARY_DIR}/build_info.py)")),
    "custom-command": ("tables", cmake("add_custom_command(OUTPUT tables.py COMMAND gen)")),
    "installed-file": ("extra", cmake("install(FILES other/extra.py DESTINATION ${PYTHON_INSTALL_DIR}/demo)",
                                      **{"other/extra.py": "x = 1\n"})),
    "installed-directory": ("extra", cmake("install(DIRECTORY other/ DESTINATION ${PYTHON_INSTALL_DIR}/demo)",
                                           **{"other/extra.py": "x = 1\n"})),
    "second-directory": ("extra", cmake("ament_python_install_package(demo PACKAGE_DIR other)",
                                        **{"other/__init__.py": "", "other/extra.py": "x = 1\n"})),
    "generated-package": ("extra", cmake("ament_python_install_package(demo PACKAGE_DIR ${CMAKE_BINARY_DIR}/demo)")),
    "installed-whole-directory": ("common", cmake(
        "install(DIRECTORY shared/common DESTINATION ${PYTHON_INSTALL_DIR}/${PROJECT_NAME})",
        **{"shared/common/__init__.py": "x = 1\n"})),
    "installed-list": ("common", cmake(
        "file(GLOB HELPERS shared/*.py)\ninstall(FILES ${HELPERS} DESTINATION ${PYTHON_INSTALL_DIR}/demo)",
        **{"shared/common.py": "x = 1\n"})),
    "installed-library-file": ("_core", cmake(
        "install(FILES ${CMAKE_CURRENT_BINARY_DIR}/_core.so DESTINATION ${PYTHON_INSTALL_DIR}/demo)")),
    "installed-into-a-new-directory": ("common", cmake(
        "install(FILES shared/k.py DESTINATION ${PYTHON_INSTALL_DIR}/demo/common)", **{"shared/k.py": ""})),
    "target-in-a-new-directory": ("bindings", cmake(
        "add_library(_core MODULE c.cpp)\ninstall(TARGETS _core DESTINATION ${PYTHON_INSTALL_DIR}/demo/bindings)")),
    "generated-in-a-new-directory": ("proto", cmake(
        "add_custom_command(OUTPUT ${CMAKE_CURRENT_BINARY_DIR}/demo/proto/a_pb2.py COMMAND protoc)")),
    "extension-in-a-new-directory": ("gen", by("ext_modules=[Extension('demo.gen._core', [])]", head=EXTENSION)),
    "python-directory-asked-for": ("extra", cmake(
        "ament_get_python_install_dir(PYD)\nset(HERE ${PYD}/demo)\ninstall(DIRECTORY other/ DESTINATION ${HERE})",
        **{"other/extra.py": "x = 1\n"})),
    "interfaces": ("msg", cmake("file(GLOB M \"msg/*.msg\")\nrosidl_generate_interfaces(${PROJECT_NAME} ${M})")),
    "protobuf": ("state_pb2", by()),
}
# what the build files say -> a module they do not make, though they have its name in them
NOT_MADE = {
    "installed-data": ("config", by("data_files=[(os.path.join('share', 'demo', 'config'), glob('config/*.yaml'))]",
                                    head="import os\nfrom glob import glob")),
    "helper-for-data": ("config", by("data_files=files('config')", head="def files(name):\n    return []")),
    "console-script": ("node", by("entry_points={'console_scripts': ['node = demo.driver:main']}")),
    "docstring": ("tables", by(head='"""Once wrote demo/tables.py"""')),
    "script-of-that-name": ("tool", {**by("scripts=['scripts/tool.py']"), "files": {"scripts/tool.py": ""}}),
    "scm-elsewhere": ("version", {**by(), "files": {"pyproject.toml": '[project]\nname = "version"\n'}}),
    "executable": ("helper", cmake("add_executable(helper src/helper.cpp)\n"
                                   "install(TARGETS helper DESTINATION lib/${PROJECT_NAME})")),
    "library": ("helper", cmake("add_library(helper SHARED a.cpp)\n"
                                "set_target_properties(helper PROPERTIES CXX_STANDARD 17)")),
    "another-extension": ("tables", cmake("pybind11_add_module(${PROJECT_NAME}_core src/core.cpp)")),
    "installed-config": ("config", cmake("install(DIRECTORY config DESTINATION share/${PROJECT_NAME})")),
    "comment": ("_core", cmake("# pybind11_add_module(_core src/core.cpp)")),
    "block-comment": ("_core", cmake("#[[\npybind11_add_module(_core src/core.cpp)\n]]")),
    "program": ("tool", cmake("install(PROGRAMS scripts/tool.py DESTINATION lib/${PROJECT_NAME})",
                              **{"scripts/tool.py": ""})),
    "data-file-beside-the-code": ("tables", cmake(
        "install(FILES other/tables.yaml DESTINATION ${PYTHON_INSTALL_DIR}/demo)", **{"other/tables.yaml": ""})),
    "other-directory-variable": ("config", cmake(
        "set(HERE share/demo)\ninstall(DIRECTORY config DESTINATION ${HERE})", **{"config/a.yaml": ""})),
    "data-beside-the-code": ("tables", cmake("install(DIRECTORY demo/ DESTINATION ${PYTHON_INSTALL_DIR}/demo)",
                                             **{"demo/tables.yaml": ""})),
}


@pytest.mark.parametrize("form", ["from demo.{} import x\n", "from .{} import x\n", "from . import {}\n"],
                         ids=["absolute", "relative", "from-the-package"])
class TestModuleTheBuildMakes:
    @pytest.mark.parametrize("name", MADE)
    def test_it_is_not_missed(self, tmp_path, form, name):
        module, built = MADE[name]
        files = {**built["files"], "demo/driver.py": form.format(module)}
        write(tmp_path, files, setup=built["setup"], cmake=built.get("cmake"))
        assert said(tmp_path) == []
        write(tmp_path, {"demo/driver.py": form.format(module)}, setup=SETUP.format(LIST),
              cmake=CMAKE.format("") if "cmake" in built else None)
        for path in ("pyproject.toml", "setup.cfg"):
            (tmp_path / "demo" / path).unlink(missing_ok=True)
        assert len(said(tmp_path)) == (module != "state_pb2")  # a module of protobuf may come from anywhere

    @pytest.mark.parametrize("name", NOT_MADE)
    def test_the_same_word_for_something_else_hides_nothing(self, tmp_path, form, name):
        module, built = NOT_MADE[name]
        package = write(tmp_path, {**built["files"], "demo/driver.py": form.format(module)},
                        setup=built["setup"], cmake=built.get("cmake"))
        assert python(package) != "ok"
        assert len(said(tmp_path)) == 1


@pytest.mark.parametrize("line,missing", [("from .{} import f", False), ("from . import {}", False),
                                          ("from .absent import f", True), ("from . import absent", True)])
@pytest.mark.parametrize("module,built", [
    ("_core", by("package_dir={'demo': 'python'}, ext_modules=[Extension('demo._core', ['c.c'])]", head=EXTENSION,
                 listed="packages=['demo']")),
    ("msg", {"setup": None, "cmake": "project(demo)\nament_python_install_package(${PROJECT_NAME} PACKAGE_DIR python)\n"
                                     "rosidl_generate_interfaces(${PROJECT_NAME} msg/A.msg)\n"}),
], ids=["extension", "interfaces"])
def test_a_package_in_a_directory_of_another_name_has_the_modules_built_for_it(tmp_path, module, built, line, missing):
    write(tmp_path, {"python/__init__.py": "", "python/n.py": line.format(module) + "\n"},
          setup=built["setup"], cmake=built.get("cmake"))
    assert len(said(tmp_path)) == missing


def test_a_module_built_for_another_directory_of_the_package_is_not_taken_for_this_one(tmp_path):
    write(tmp_path, {"demo/one/__init__.py": "", "demo/two/__init__.py": "", "demo/two/n.py": "from ._core import f\n"},
          **{"setup": by("ext_modules=[Extension('demo.one._core', [])]", head=EXTENSION)["setup"]})
    assert len(said(tmp_path)) == 1


def test_a_large_init_is_read_once_for_all_that_import_from_it(tmp_path):
    names = [f"m{number}" for number in range(10)]
    write(tmp_path, {"demo/__init__.py": "x = [1, 2, 3]\n" * 3000, **{f"demo/{name}.py": "" for name in names},
                     **{f"demo/n{number}.py": "".join(f"from . import {name}\n" for name in names)
                        for number in range(60)}})
    started = time.process_time()
    assert said(tmp_path) == []
    assert time.process_time() - started < 2.5


class TestRelativeImport:
    TREE = {"demo/mod.py": "A = 1\n", "demo/sub/__init__.py": "", "demo/sub/leaf.py": "B = 1\n"}

    @pytest.mark.parametrize("path,line,result", [
        ("demo/driver.py", "from . import absent", "ImportError"),
        ("demo/driver.py", "from . import absent as other", "ImportError"),
        ("demo/driver.py", "from .missing import Thing", "ModuleNotFoundError"),
        ("demo/driver.py", "from .missing import *", "ModuleNotFoundError"),
        ("demo/driver.py", "from .mod import absent", "ImportError"),
        ("demo/driver.py", "from .sub.missing import Thing", "ModuleNotFoundError"),
        ("demo/driver.py", "from .sub import absent", "ImportError"),
        ("demo/sub/node.py", "from .. import absent", "ImportError"),
        ("demo/sub/node.py", "from ..missing import Thing", "ModuleNotFoundError"),
        ("demo/sub/node.py", "from . import mod", "ImportError"),
        ("demo/__init__.py", "from .missing import Thing", "ModuleNotFoundError"),
        ("demo/driver.py", "from . import mod", "ok"),
        ("demo/driver.py", "from . import mod, sub", "ok"),
        ("demo/driver.py", "from .mod import A", "ok"),
        ("demo/driver.py", "from .sub.leaf import B", "ok"),
        ("demo/driver.py", "from . import *", "ok"),
        ("demo/driver.py", "from . import __name__ as name", "ok"),
        ("demo/sub/node.py", "from .. import mod", "ok"),
        ("demo/sub/node.py", "from ..mod import A", "ok"),
        ("demo/sub/node.py", "from ..sub.leaf import B", "ok"),
        ("demo/__init__.py", "from .mod import A", "ok"),
        ("demo/__init__.py", "from . import mod", "ok"),
    ])
    def test_the_check_says_what_python_does(self, tmp_path, path, line, result):
        package = write(tmp_path, {**self.TREE, path: line + "\n"})
        module = path[:-3].replace("/", ".").replace(".__init__", "")
        assert python(package, module) == result
        issues = said(tmp_path)
        assert [(issue["severity"], issue["file"], issue["line"]) for issue in issues] == (
            [("error", f"demo/{path}", 1)] if result != "ok" else [])
        assert all(f"raises {result} when this file is loaded" in issue["message"] for issue in issues)

    def test_the_text_names_the_statement_and_the_package(self, tmp_path):
        write(tmp_path, {"demo/driver.py": "from . import absent\nfrom .missing import Thing\n"})
        first, second = said(tmp_path)
        assert "`from . import absent`: demo/__init__.py defines no `absent`" in first["message"]
        assert "`from .missing import ...`: the package demo has no module `missing`" in second["message"]

    @pytest.mark.parametrize("init", [
        "absent = 1\n", "def __getattr__(name):\n    return name\n", "from .mod import *\nimport os as absent\n",
        "globals()['absent'] = 1\n"])
    def test_a_name_the_package_gives_itself(self, tmp_path, init):
        package = write(tmp_path, {**self.TREE, "demo/__init__.py": init, "demo/driver.py": "from . import absent\n"})
        assert python(package) == "ok"
        assert said(tmp_path) == []

    @pytest.mark.parametrize("place", ["demo/__init__.py", "demo/register.py"])
    def test_a_module_the_package_registers_itself(self, tmp_path, place):
        text = ("import sys\nimport types\nmissing = sys.modules['demo.missing'] = types.ModuleType('missing')\n"
                "missing.Thing = 1\n")
        package = write(tmp_path, {"demo/__init__.py": "from .register import missing\n", place: text,
                                   "demo/driver.py": "from .missing import Thing\n"})
        assert python(package) == "ok"
        assert said(tmp_path) == []

    @pytest.mark.parametrize("files", [
        {"loose/driver.py": "from . import absent\nfrom .missing import Thing\n"},  # no __init__.py: not judged
        {"demo/driver.py": "from .. import absent\nfrom ..missing import Thing\nfrom ...far import Thing\n",
         "__init__.py": "", "../far.py": "", "../far/__init__.py": ""},
        {"demo/driver.py": "from .gone.missing import Thing\n"},
        {"demo/driver.py": "try:\n    from .missing import Thing\nexcept ImportError:\n    Thing = None\n"},
        {"demo/test_driver.py": "from .missing import Thing\n"},
    ], ids=["no-package", "above-the-package", "parent-missing", "guarded", "test-file"])
    def test_what_is_not_judged(self, tmp_path, files):
        write(tmp_path, files)
        assert said(tmp_path) == []


@pytest.mark.parametrize("module", [".", "demo."], ids=["relative", "absolute"])
class TestPackageThatChangesItsPath:
    EXTENDED = "__path__ = __import__('pkgutil').extend_path(__path__, __name__)\n"

    @pytest.mark.parametrize("init,place,paths", [
        (EXTENDED, "more/demo", ("", "more")),
        ("import os\n__path__.append(os.path.join(os.path.dirname(__file__), 'gen'))\n", "demo/gen", ("",)),
        ("import os\n__path__ += [os.path.join(os.path.dirname(__file__), 'gen')]\n", "demo/gen", ("",)),
        ("import os\n__path__[:] = [__path__[0], os.path.join(__path__[0], 'gen')]\n", "demo/gen", ("",)),
    ], ids=["extend_path", "append", "add", "slice"])
    def test_its_modules_may_lie_elsewhere(self, tmp_path, module, init, place, paths):
        package = write(tmp_path, {
            "demo/__init__.py": init, f"{place}/other.py": "P = 1\n",
            "demo/driver.py": f"from {module}other import P\nfrom {module.rstrip('.') or '.'} import other\n",
            **({f"{place}/__init__.py": init} if place != "demo/gen" else {})})
        assert python(package, paths=paths) == "ok"
        assert said(tmp_path) == []

    @pytest.mark.parametrize("init", [
        "import pkgutil\nNAMES = [item.name for item in pkgutil.iter_modules(__path__)]\n",
        "FOLDERS = list(__path__)\n", "FIRST = __path__[0]\n", "for folder in __path__:\n    assert folder\n"])
    def test_a_package_that_only_reads_it(self, tmp_path, module, init):
        package = write(tmp_path, {"demo/__init__.py": init, "demo/driver.py": f"from {module}other import P\n"})
        assert python(package) == "ModuleNotFoundError"
        assert len(said(tmp_path)) == 1


@pytest.mark.parametrize("module", [".", "demo."], ids=["relative", "absolute"])
@pytest.mark.parametrize("errors,name,result", [
    ("ImportError", "missing", "ok"), ("ModuleNotFoundError", "missing", "ok"), ("Exception", "missing", "ok"),
    ("OSError, ImportError", "missing", "ok"), ("ImportError", "mod", "ok"),
    ("ModuleNotFoundError", "mod", "ImportError"),
    ("AttributeError", "missing", "ModuleNotFoundError")])
def test_an_import_whose_error_is_suppressed(tmp_path, module, errors, name, result):
    package = write(tmp_path, {"demo/mod.py": "", "demo/driver.py": (
        f"import contextlib\nwith contextlib.suppress({errors}):\n    from {module}{name} import Thing\n")})
    assert python(package) == result
    assert len(said(tmp_path)) == (result != "ok")


def test_an_import_in_a_function_defined_under_suppress(tmp_path):
    # The function runs later, when nothing suppresses its error.
    write(tmp_path, {"demo/driver.py": ("import contextlib\nwith contextlib.suppress(ImportError):\n"
                                        "    def late():\n        from .missing import Thing\n        return Thing\n")})
    issue, = said(tmp_path)
    assert "raises ModuleNotFoundError when this line runs" in issue["message"]
