#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""
Language runtime configuration: LanguageConfig DTO, path constants, and seed data.

This module is imported by language_registry (which re-exports everything) and by
language_configs.py itself. Do not import language_registry from here — that would
create a circular dependency.
"""

from __future__ import annotations

from dataclasses import dataclass

SANDBOX_DIR = "/sandbox"
BINARY_PATH = f"{SANDBOX_DIR}/solution"
JAR_PATH = f"{SANDBOX_DIR}/solution.jar"
JS_PATH = f"{SANDBOX_DIR}/solution.js"
INPUT_PATH = f"{SANDBOX_DIR}/input"
STDOUT_PATH = f"{SANDBOX_DIR}/stdout"
STDERR_PATH = f"{SANDBOX_DIR}/stderr"
PYTHON3_PATH = "/usr/local/bin/python3"
PYPY3_PATH = "/usr/local/lib/pypy3/bin/pypy3"
JAVA_PATH = "/opt/java/openjdk/bin/java"
NODE_PATH = "/usr/local/bin/node"
DOTNET_PATH = "/usr/bin/dotnet"
LUA_PATH = "/usr/local/bin/lua"
LUAC_PATH = "/usr/local/bin/luac"
SWIPL_PATH = "/usr/bin/swipl"
RUBY_PATH = "/usr/local/bin/ruby"
PERL_PATH = "/usr/local/bin/perl"
BASH_PATH = "/bin/bash"
PHP_PATH = "/usr/local/bin/php"
OCAMLOPT_PATH = "/usr/bin/ocamlopt"
SCALA_CLASSES_DIR = f"{SANDBOX_DIR}/classes"
SCALA_LIB_DIR = "/opt/scala3/lib"
HBMK2_PATH = "/opt/harbour/bin/hbmk2"
NOCA_HARBOUR_LIB_DIR = "/opt/noca-harbour/lib"


@dataclass(frozen=True)
class LanguageConfig:
    id: str
    name: str
    icon: str
    highlightjs_language: str
    ace_mode: str
    compile_image: str
    run_image: str
    compile_cmd: list[str] | None
    run_cmd: list[str]
    source_filename: str
    default_extension: str
    artifact_path: str
    artifact_is_source: bool = False
    compile_timeout_s: float = 60.0
    profiling_repetitions_default: int = 3
    profiled_pids_floor: int = 32
    active: bool = True
    version: str | None = None
    stdout_flush_hint: str | None = None


def default_language_configs() -> list[LanguageConfig]:
    return [
        LanguageConfig(
            id="gcc-c17",
            name="C (GCC, C17)",
            icon="devicon-c-original",
            highlightjs_language="c",
            ace_mode="c_cpp",
            compile_image="noca/judge-gcc-c17:compile",
            run_image="noca/judge-gcc-c17:run",
            compile_cmd=[
                "gcc",
                "-std=gnu17",
                "-O2",
                "-D_GNU_SOURCE",
                "-o",
                BINARY_PATH,
                f"{SANDBOX_DIR}/source.c",
                "-lm",
            ],
            run_cmd=[BINARY_PATH],
            source_filename="source.c",
            default_extension=".c",
            artifact_path=BINARY_PATH,
            compile_timeout_s=30.0,
            profiling_repetitions_default=10,
            profiled_pids_floor=32,
            version="gcc version 14.2.0 (Debian 14.2.0-19)",
            stdout_flush_hint="`fflush(stdout);`",
        ),
        LanguageConfig(
            id="gcc-cpp23",
            name="C++ (G++, C++23)",
            icon="devicon-cplusplus-plain",
            highlightjs_language="cpp",
            ace_mode="c_cpp",
            compile_image="noca/judge-gcc-cpp23:compile",
            run_image="noca/judge-gcc-cpp23:run",
            compile_cmd=[
                "g++",
                "-std=gnu++23",
                "-O2",
                "-o",
                BINARY_PATH,
                f"{SANDBOX_DIR}/source.cpp",
            ],
            run_cmd=[BINARY_PATH],
            source_filename="source.cpp",
            default_extension=".cpp",
            artifact_path=BINARY_PATH,
            compile_timeout_s=30.0,
            profiling_repetitions_default=10,
            profiled_pids_floor=32,
            version="gcc version 14.2.0 (Debian 14.2.0-19)",
            stdout_flush_hint="`cout << flush;` or `cout << endl;`",
        ),
        LanguageConfig(
            id="python3",
            name="Python 3.14",
            icon="devicon-python-plain-wordmark",
            highlightjs_language="python",
            ace_mode="python",
            compile_image="noca/judge-python3:compile",
            run_image="noca/judge-python3:run",
            compile_cmd=[
                PYTHON3_PATH,
                "-m",
                "py_compile",
                f"{SANDBOX_DIR}/source.py",
            ],
            run_cmd=[
                PYTHON3_PATH,
                "-u",
                f"{SANDBOX_DIR}/source.py",
            ],
            source_filename="source.py",
            default_extension=".py",
            artifact_path=f"{SANDBOX_DIR}/source.py",
            artifact_is_source=True,
            compile_timeout_s=10.0,
            profiling_repetitions_default=3,
            profiled_pids_floor=32,
            version="Python 3.14.4",
            stdout_flush_hint="`print(..., flush=True)` or `sys.stdout.flush()`",
        ),
        LanguageConfig(
            id="pypy3",
            name="Python 3.12 (PyPy 8.0.1)",
            icon="noca-pypy",
            highlightjs_language="python",
            ace_mode="python",
            compile_image="noca/judge-pypy3:compile",
            run_image="noca/judge-pypy3:run",
            compile_cmd=[PYPY3_PATH, "-m", "py_compile", f"{SANDBOX_DIR}/source.py"],
            run_cmd=[PYPY3_PATH, "-u", f"{SANDBOX_DIR}/source.py"],
            source_filename="source.py",
            default_extension=".py",
            artifact_path=f"{SANDBOX_DIR}/source.py",
            artifact_is_source=True,
            compile_timeout_s=10.0,
            profiling_repetitions_default=3,
            profiled_pids_floor=32,
            version="Python 3.12.15 / PyPy 8.0.1",
            stdout_flush_hint="`print(..., flush=True)` or `sys.stdout.flush()`",
        ),
        LanguageConfig(
            id="java",
            name="Java",
            icon="devicon-java-plain-wordmark",
            highlightjs_language="java",
            ace_mode="java",
            compile_image="noca/judge-java:compile",
            run_image="noca/judge-java:run",
            compile_cmd=[
                "sh",
                "-c",
                (
                    "javac -encoding UTF-8 -d /sandbox /sandbox/Main.java && "
                    "jar cfe /sandbox/solution.jar Main -C /sandbox ."
                ),
            ],
            run_cmd=[
                JAVA_PATH,
                "-Xss64m",
                "-Xmx256m",
                # Determinism flags (found in 2017): remove major sources of non-deterministic
                # JVM scheduling so that identical submissions produce consistent timings.
                "-Xbatch",
                "-XX:+UseSerialGC",
                "-XX:-TieredCompilation",
                "-XX:CICompilerCount=1",
                "-jar",
                JAR_PATH,
            ],
            source_filename="Main.java",
            default_extension=".java",
            artifact_path=JAR_PATH,
            version="OpenJDK 25.0.3+9 (Eclipse Temurin)",
            stdout_flush_hint="`System.out.flush();`",
        ),
        LanguageConfig(
            id="javascript",
            name="JavaScript (Node.js)",
            icon="devicon-javascript-plain",
            highlightjs_language="javascript",
            ace_mode="javascript",
            compile_image="noca/judge-javascript:compile",
            run_image="noca/judge-javascript:run",
            compile_cmd=[
                "node",
                "--check",
                f"{SANDBOX_DIR}/source.js",
            ],
            run_cmd=[
                NODE_PATH,
                f"{SANDBOX_DIR}/source.js",
            ],
            source_filename="source.js",
            default_extension=".js",
            artifact_path=f"{SANDBOX_DIR}/source.js",
            artifact_is_source=True,
            compile_timeout_s=10.0,
            profiling_repetitions_default=3,
            profiled_pids_floor=32,
            version="node v24.18.0",
            stdout_flush_hint=(
                "Use `process.stdout.write(...)`; wait for its callback or drain when `write()` returns false."
            ),
        ),
        LanguageConfig(
            id="kotlin",
            name="Kotlin",
            icon="devicon-kotlin-plain",
            highlightjs_language="kotlin",
            ace_mode="kotlin",
            compile_image="noca/judge-kotlin:compile",
            run_image="noca/judge-kotlin:run",
            compile_cmd=[
                "kotlinc",
                f"{SANDBOX_DIR}/Main.kt",
                "-include-runtime",
                "-d",
                JAR_PATH,
            ],
            run_cmd=[
                JAVA_PATH,
                "-Xss64m",
                "-Xmx256m",
                "-jar",
                JAR_PATH,
            ],
            source_filename="Main.kt",
            default_extension=".kt",
            artifact_path=JAR_PATH,
            compile_timeout_s=120.0,
            profiling_repetitions_default=10,
            profiled_pids_floor=32,
            version="kotlinc-jvm 2.3.0 (JRE 25.0.3+9-LTS)",
            stdout_flush_hint="`System.out.flush()`",
        ),
        LanguageConfig(
            id="fpc-pascal",
            name="Pascal (FPC)",
            icon="devicon-delphi-plain",
            highlightjs_language="delphi",
            ace_mode="pascal",
            compile_image="noca/judge-fpc-pascal:compile",
            run_image="noca/judge-fpc-pascal:run",
            compile_cmd=[
                "fpc",
                "-O2",
                f"-o{BINARY_PATH}",
                f"{SANDBOX_DIR}/source.pas",
            ],
            run_cmd=[BINARY_PATH],
            source_filename="source.pas",
            default_extension=".pas",
            artifact_path=BINARY_PATH,
            version="Free Pascal Compiler 3.2.2",
            stdout_flush_hint="`Flush(Output);`",
        ),
        LanguageConfig(
            id="go",
            name="Go",
            icon="devicon-go-original-wordmark",
            highlightjs_language="go",
            ace_mode="golang",
            compile_image="noca/judge-go:compile",
            run_image="noca/judge-go:run",
            compile_cmd=[
                "go",
                "build",
                "-trimpath",
                "-ldflags=-s -w",
                "-o",
                BINARY_PATH,
                f"{SANDBOX_DIR}/source.go",
            ],
            run_cmd=[BINARY_PATH],
            source_filename="source.go",
            default_extension=".go",
            artifact_path=BINARY_PATH,
            compile_timeout_s=30.0,
            profiling_repetitions_default=10,
            profiled_pids_floor=32,
            version="go version go1.26.2 linux/amd64",
            stdout_flush_hint="If using `bufio.Writer`, call `writer.Flush()`.",
        ),
        LanguageConfig(
            id="rust",
            name="Rust",
            icon="devicon-rust-original",
            highlightjs_language="rust",
            ace_mode="rust",
            compile_image="noca/judge-rust:compile",
            run_image="noca/judge-rust:run",
            compile_cmd=[
                "rustc",
                "--edition=2024",
                "-O",
                "-C",
                "debuginfo=0",
                "-C",
                "panic=abort",
                "-o",
                BINARY_PATH,
                f"{SANDBOX_DIR}/source.rs",
            ],
            run_cmd=[BINARY_PATH],
            source_filename="source.rs",
            default_extension=".rs",
            artifact_path=BINARY_PATH,
            compile_timeout_s=60.0,
            profiling_repetitions_default=10,
            profiled_pids_floor=32,
            version="rustc 1.96.1",
            stdout_flush_hint="`use std::io::Write; std::io::stdout().flush().unwrap();`",
        ),
        LanguageConfig(
            id="c-sharp",
            name="C# (.NET)",
            icon="devicon-csharp-plain-wordmark",
            highlightjs_language="csharp",
            ace_mode="csharp",
            compile_image="noca/judge-c-sharp:compile",
            run_image="noca/judge-c-sharp:run",
            compile_cmd=[
                "sh",
                "-c",
                (
                    # File-based apps (.NET 10) let a single .cs file carry #:package,
                    # #:sdk, #:project, and #:property directives that would let a
                    # submission pull NuGet packages, switch SDKs (e.g. ASP.NET Core),
                    # or reference paths outside the sandbox. None of that is part of
                    # the single-file, no-dependencies contract, so any such directive
                    # is rejected up front.
                    "if grep -Eq '^[[:space:]]*#:' /sandbox/source.cs; then "
                    "echo 'File-based app directives are not allowed.' >&2; "
                    "exit 1; "
                    "fi && "
                    "printf '%s\\n' "
                    '\'<?xml version="1.0" encoding="utf-8"?>\' '
                    "'<configuration>' "
                    "'  <packageSources><clear /></packageSources>' "
                    "'</configuration>' "
                    "> /sandbox/NuGet.Config && "
                    "dotnet publish /sandbox/source.cs "
                    "-c Release "
                    "--self-contained false "
                    "-p:PublishAot=false "
                    "-p:UseAppHost=false "
                    "-p:AssemblyName=solution "
                    "-p:DebugType=None "
                    "-p:DebugSymbols=false "
                    "--configfile /sandbox/NuGet.Config "
                    "--ignore-failed-sources "
                    "--nologo "
                    "-o /sandbox/out && "
                    "tar -cf /sandbox/solution.tar -C /sandbox/out ."
                ),
            ],
            run_cmd=[
                "/bin/sh",
                "-c",
                (
                    "rm -rf /sandbox/csharp-run && "
                    "mkdir -p /sandbox/csharp-run && "
                    "tar -xf /sandbox/solution.tar -C /sandbox/csharp-run && "
                    "export DOTNET_EnableWriteXorExecute=0 && "
                    f"exec {DOTNET_PATH} /sandbox/csharp-run/solution.dll"
                ),
            ],
            source_filename="source.cs",
            default_extension=".cs",
            artifact_path=f"{SANDBOX_DIR}/solution.tar",
            compile_timeout_s=120.0,
            profiling_repetitions_default=10,
            profiled_pids_floor=32,
            version="dotnet 10.0.301",
            stdout_flush_hint="`Console.Out.Flush();`",
        ),
        LanguageConfig(
            id="haskell",
            name="Haskell (GHC)",
            icon="devicon-haskell-plain",
            highlightjs_language="haskell",
            ace_mode="haskell",
            compile_image="noca/judge-haskell:compile",
            run_image="noca/judge-haskell:run",
            compile_cmd=[
                "ghc",
                "-O2",
                "-o",
                BINARY_PATH,
                f"{SANDBOX_DIR}/source.hs",
            ],
            run_cmd=[BINARY_PATH],
            source_filename="source.hs",
            default_extension=".hs",
            artifact_path=BINARY_PATH,
            compile_timeout_s=60.0,
            profiling_repetitions_default=10,
            profiled_pids_floor=32,
            version="The Glorious Glasgow Haskell Compilation System, version 9.6.6",
            stdout_flush_hint="`hFlush stdout`",
        ),
        LanguageConfig(
            id="lua",
            name="Lua",
            icon="devicon-lua-plain-wordmark",
            highlightjs_language="lua",
            ace_mode="lua",
            compile_image="noca/judge-lua:compile",
            run_image="noca/judge-lua:run",
            compile_cmd=[
                LUAC_PATH,
                "-p",
                f"{SANDBOX_DIR}/source.lua",
            ],
            run_cmd=[
                LUA_PATH,
                f"{SANDBOX_DIR}/source.lua",
            ],
            source_filename="source.lua",
            default_extension=".lua",
            artifact_path=f"{SANDBOX_DIR}/source.lua",
            artifact_is_source=True,
            compile_timeout_s=10.0,
            profiling_repetitions_default=3,
            version="Lua 5.5.0",
            stdout_flush_hint="`io.stdout:flush()`",
        ),
        LanguageConfig(
            id="prolog",
            name="Prolog (SWI)",
            icon="devicon-prolog-plain",
            highlightjs_language="prolog",
            ace_mode="prolog",
            compile_image="noca/judge-prolog:compile",
            run_image="noca/judge-prolog:run",
            compile_cmd=[
                SWIPL_PATH,
                "-q",
                "--on-error=status",
                "-g",
                "halt",
                "-t",
                "halt",
                f"{SANDBOX_DIR}/source.pl",
            ],
            run_cmd=[
                SWIPL_PATH,
                "-q",
                "-O",
                f"{SANDBOX_DIR}/source.pl",
            ],
            source_filename="source.pl",
            default_extension=".pl",
            artifact_path=f"{SANDBOX_DIR}/source.pl",
            artifact_is_source=True,
            compile_timeout_s=15.0,
            profiling_repetitions_default=3,
            version="SWI-Prolog version 9.2.9",
            stdout_flush_hint="`flush_output.` or `flush_output(current_output).`",
        ),
        LanguageConfig(
            id="fortran",
            name="Fortran (gfortran)",
            icon="devicon-fortran-original",
            highlightjs_language="fortran",
            ace_mode="fortran",
            compile_image="noca/judge-fortran:compile",
            run_image="noca/judge-fortran:run",
            compile_cmd=[
                "gfortran",
                "-O2",
                "-std=f2018",
                "-o",
                BINARY_PATH,
                f"{SANDBOX_DIR}/source.f90",
            ],
            run_cmd=[BINARY_PATH],
            source_filename="source.f90",
            default_extension=".f90",
            artifact_path=BINARY_PATH,
            compile_timeout_s=30.0,
            profiling_repetitions_default=10,
            profiled_pids_floor=32,
            version="GNU Fortran (Debian 14.2.0-19) 14.2.0",
            stdout_flush_hint="`use iso_fortran_env, only: output_unit; flush(output_unit)`",
        ),
        LanguageConfig(
            id="swift",
            name="Swift",
            icon="devicon-swift-plain",
            highlightjs_language="swift",
            ace_mode="swift",
            compile_image="noca/judge-swift:compile",
            run_image="noca/judge-swift:run",
            # The Static Linux SDK (musl) produces a fully self-contained binary, so the
            # run image needs no Swift runtime and the sandbox needs no directory binds.
            # `--swift-sdk` is a SwiftPM-only selector (swiftc does not accept it), so the
            # single source file is wrapped in a throwaway package and built with
            # `swift build`. The musl target triple is arch-dependent; pick it at runtime
            # via uname so the one shared command works on both amd64 and arm64.
            compile_cmd=[
                "sh",
                "-c",
                (
                    f"mkdir -p {SANDBOX_DIR}/pkg/Sources/solution && "
                    f"cp {SANDBOX_DIR}/source.swift {SANDBOX_DIR}/pkg/Sources/solution/main.swift && "
                    "printf '%s\\n' "
                    "'// swift-tools-version:6.0' "
                    "'import PackageDescription' "
                    '\'let package = Package(name: "solution", '
                    'targets: [.executableTarget(name: "solution", path: "Sources/solution")])\' '
                    f"> {SANDBOX_DIR}/pkg/Package.swift && "
                    f"cd {SANDBOX_DIR}/pkg && "
                    'swift build -c release --swift-sdk "$(uname -m)-swift-linux-musl" '
                    "--product solution && "
                    'cp "$(swift build -c release --swift-sdk "$(uname -m)-swift-linux-musl" '
                    f'--show-bin-path)/solution" {BINARY_PATH}'
                ),
            ],
            run_cmd=[BINARY_PATH],
            source_filename="source.swift",
            default_extension=".swift",
            artifact_path=BINARY_PATH,
            compile_timeout_s=120.0,
            profiling_repetitions_default=10,
            profiled_pids_floor=32,
            version="Swift version 6.3.2 (swift-6.3.2-RELEASE)",
            stdout_flush_hint="`import Glibc; fflush(stdout)`",
        ),
        LanguageConfig(
            id="ruby",
            name="Ruby",
            icon="devicon-ruby-plain",
            highlightjs_language="ruby",
            ace_mode="ruby",
            compile_image="noca/judge-ruby:compile",
            run_image="noca/judge-ruby:run",
            compile_cmd=[
                RUBY_PATH,
                "-c",
                f"{SANDBOX_DIR}/source.rb",
            ],
            run_cmd=[
                RUBY_PATH,
                f"{SANDBOX_DIR}/source.rb",
            ],
            source_filename="source.rb",
            default_extension=".rb",
            artifact_path=f"{SANDBOX_DIR}/source.rb",
            artifact_is_source=True,
            compile_timeout_s=10.0,
            profiling_repetitions_default=3,
            version="ruby 4.0.5",
            stdout_flush_hint="`$stdout.flush` or set `$stdout.sync = true`",
        ),
        LanguageConfig(
            id="bash",
            name="Bash",
            icon="devicon-bash-plain",
            highlightjs_language="bash",
            ace_mode="sh",
            compile_image="noca/judge-bash:compile",
            run_image="noca/judge-bash:run",
            compile_cmd=[
                BASH_PATH,
                "-n",
                f"{SANDBOX_DIR}/source.sh",
            ],
            run_cmd=[
                BASH_PATH,
                f"{SANDBOX_DIR}/source.sh",
            ],
            source_filename="source.sh",
            default_extension=".sh",
            artifact_path=f"{SANDBOX_DIR}/source.sh",
            artifact_is_source=True,
            compile_timeout_s=10.0,
            profiling_repetitions_default=3,
            version="GNU bash, version 5.2.37(1)-release",
            stdout_flush_hint=(
                "Bash builtins like `printf` and `echo` write directly; avoid buffered external commands."
            ),
        ),
        LanguageConfig(
            id="perl",
            name="Perl",
            icon="devicon-perl-plain",
            highlightjs_language="perl",
            ace_mode="perl",
            compile_image="noca/judge-perl:compile",
            run_image="noca/judge-perl:run",
            compile_cmd=[
                PERL_PATH,
                "-c",
                f"{SANDBOX_DIR}/source.pl",
            ],
            run_cmd=[
                PERL_PATH,
                f"{SANDBOX_DIR}/source.pl",
            ],
            source_filename="source.pl",
            default_extension=".pl",
            artifact_path=f"{SANDBOX_DIR}/source.pl",
            artifact_is_source=True,
            compile_timeout_s=10.0,
            profiling_repetitions_default=3,
            version="This is perl 5, version 42, subversion 2 (v5.42.2)",
            stdout_flush_hint="`use IO::Handle; STDOUT->flush();` or set `$| = 1;`",
        ),
        LanguageConfig(
            id="scala",
            name="Scala",
            icon="devicon-scala-plain",
            highlightjs_language="scala",
            ace_mode="scala",
            compile_image="noca/judge-scala:compile",
            run_image="noca/judge-scala:run",
            # scalac emits bare class files that still need the Scala runtime, and unlike
            # kotlinc it has no `-include-runtime`. The Scala library jars are therefore
            # unpacked alongside the compiled classes and the whole tree is sealed into one
            # self-contained jar, so the run image stays a plain JRE (identical to Kotlin's)
            # and the sandbox needs no Scala-specific binds. `jar` is the JDK's own tool, so
            # the compile image ships no archive utility of its own.
            compile_cmd=[
                "sh",
                "-c",
                (
                    f"mkdir -p {SCALA_CLASSES_DIR} && "
                    f"scalac -d {SCALA_CLASSES_DIR} {SANDBOX_DIR}/Main.scala && "
                    f"cd {SCALA_CLASSES_DIR} && "
                    f"for lib in {SCALA_LIB_DIR}/scala3-library_3-*.jar "
                    f'{SCALA_LIB_DIR}/scala-library-*.jar; do jar xf "$lib"; done && '
                    # The library jars carry their own manifest and module descriptor;
                    # both would collide with the entry point written by `jar cfe`.
                    "rm -rf META-INF module-info.class && "
                    f"jar cfe {JAR_PATH} Main -C {SCALA_CLASSES_DIR} ."
                ),
            ],
            run_cmd=[
                JAVA_PATH,
                "-Xss64m",
                "-Xmx256m",
                "-jar",
                JAR_PATH,
            ],
            source_filename="Main.scala",
            default_extension=".scala",
            artifact_path=JAR_PATH,
            compile_timeout_s=180.0,
            profiling_repetitions_default=10,
            profiled_pids_floor=32,
            version="Scala compiler version 3.3.8 (JRE 25.0.3+9-LTS)",
            stdout_flush_hint="`Console.flush()` or `System.out.flush()`",
        ),
        LanguageConfig(
            id="ocaml",
            name="OCaml",
            icon="devicon-ocaml-plain",
            highlightjs_language="ocaml",
            ace_mode="ocaml",
            compile_image="noca/judge-ocaml:compile",
            run_image="noca/judge-ocaml:run",
            # ocamlopt (native) rather than ocamlc (bytecode): the result is an ordinary
            # ELF binary, so the run image carries no OCaml runtime and needs no sandbox
            # directory binds — the same model as Go and Rust.
            # No `-O2`: that flag exists only in a flambda-configured compiler, and Debian
            # ships no flambda variant. Plain ocamlopt already emits optimized native code.
            compile_cmd=[
                OCAMLOPT_PATH,
                "-o",
                BINARY_PATH,
                f"{SANDBOX_DIR}/source.ml",
            ],
            run_cmd=[BINARY_PATH],
            source_filename="source.ml",
            default_extension=".ml",
            artifact_path=BINARY_PATH,
            compile_timeout_s=60.0,
            profiling_repetitions_default=10,
            profiled_pids_floor=32,
            version="The OCaml native-code compiler, version 5.3.0",
            stdout_flush_hint="`flush stdout`",
        ),
        LanguageConfig(
            id="php",
            name="PHP",
            icon="devicon-php-plain",
            highlightjs_language="php",
            ace_mode="php",
            compile_image="noca/judge-php:compile",
            run_image="noca/judge-php:run",
            compile_cmd=[
                PHP_PATH,
                "-l",
                f"{SANDBOX_DIR}/source.php",
            ],
            run_cmd=[
                PHP_PATH,
                f"{SANDBOX_DIR}/source.php",
            ],
            source_filename="source.php",
            default_extension=".php",
            artifact_path=f"{SANDBOX_DIR}/source.php",
            artifact_is_source=True,
            compile_timeout_s=10.0,
            profiling_repetitions_default=3,
            version="PHP 8.5.8 (cli)",
            stdout_flush_hint="`flush();` (call `ob_flush();` first if output buffering is enabled)",
        ),
        LanguageConfig(
            id="harbour",
            name="Clipper (Harbour)",
            # devicon has no Clipper or xBase icon; MS-DOS is the platform Clipper is known for.
            icon="devicon-msdos-plain",
            # Neither highlight.js nor Ace ships an xBase mode.
            highlightjs_language="plaintext",
            ace_mode="text",
            compile_image="noca/judge-harbour:compile",
            run_image="noca/judge-harbour:run",
            # hbmk2 translates the .prg to C and links a native binary with the Harbour
            # runtime static, so the run image needs no Harbour files and no sandbox binds.
            # -gtcgi: the plain stdout terminal driver, since a judge has no screen.
            # -quiet -q0: silence hbmk2 and the compiler banner, which would otherwise fill
            # the compile log of every successful submission.
            # -lnocaio: the NOCA stdin/stdout helpers (NocaReadLine() and friends), built
            # into the compile image from containers/languages/harbour/compile/nocaio.prg.
            compile_cmd=[
                HBMK2_PATH,
                "-static",
                "-gtcgi",
                "-quiet",
                "-q0",
                f"-L{NOCA_HARBOUR_LIB_DIR}",
                "-lnocaio",
                f"-o{BINARY_PATH}",
                f"{SANDBOX_DIR}/source.prg",
            ],
            run_cmd=[BINARY_PATH],
            source_filename="source.prg",
            default_extension=".prg",
            artifact_path=BINARY_PATH,
            compile_timeout_s=30.0,
            profiling_repetitions_default=10,
            profiled_pids_floor=32,
            version="Harbour 3.2.1dev (r2609292008)",
            stdout_flush_hint="Not needed: `NocaWrite()` and `NocaWriteLn()` write straight to stdout",
        ),
    ]


def default_language_registry() -> dict[str, LanguageConfig]:
    return {language.id: language for language in default_language_configs()}


def default_extension_for_language(language_id: str) -> str:
    """Return the source-file extension for a language id from the seed configs.

    Args:
        language_id: The language identifier to resolve.

    Returns:
        The dotted extension (e.g. ``".py"``) for the language, or ``".txt"``
        when the id is not present in the default configuration.
    """
    language = default_language_registry().get(language_id)
    if language is None:
        return ".txt"
    return language.default_extension


def default_language_seed_rows() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for language in default_language_configs():
        rows.append(
            {
                "id": language.id,
                "name": language.name,
                "icon": language.icon,
                "compile_image": language.compile_image,
                "run_image": language.run_image,
                "compile_cmd": list(language.compile_cmd) if language.compile_cmd else None,
                "run_cmd": list(language.run_cmd),
                "source_filename": language.source_filename,
                "artifact_path": language.artifact_path,
                "artifact_is_source": language.artifact_is_source,
                "compile_timeout_s": language.compile_timeout_s,
                "profiling_repetitions_default": language.profiling_repetitions_default,
                "profiled_pids_floor": language.profiled_pids_floor,
                "version": language.version,
                "stdout_flush_hint": language.stdout_flush_hint,
                "active": True,
            }
        )
    return rows
