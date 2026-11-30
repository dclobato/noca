# Judge Language Reference

This document summarizes what contestant code can rely on inside the NOCA judge containers.

The source of truth is:
- the Dockerfiles under `containers/languages/`
- the compile/run commands in `shared/language_registry.py`

## General Rules

- Submissions are single-file only.
- Contestant code runs as the unprivileged `judge` user.
- There is no outbound package installation during judging.
- NOCA standardizes judge images on Debian-family or other mainstream glibc-based images.
  This replaces the earlier Alpine-based mix so runtime loader paths and `isolate`
  binds remain predictable across languages.

## Supported Languages

| Language ID | Source file | Compile image | Run image | What teams can use |
| --- | --- | --- | --- | --- |
| `gcc-c17` | `source.c` | `debian:trixie-slim` + `gcc` + `libc6-dev` | `debian:trixie-slim` | GNU C17, GCC from Debian trixie, glibc / C standard library, math library via `-lm` |
| `gcc-cpp23` | `source.cpp` | `debian:trixie-slim` + `g++` + `libc6-dev` | `debian:trixie-slim` + `libstdc++6` | GNU C++23 with GCC from Debian trixie / libstdc++ standard library |
| `pypy3` | `source.py` | `debian:trixie-slim` + PyPy 8.0.1 | `debian:trixie-slim` + PyPy 8.0.1 | Python 3.12.15 standard library, JIT enabled |
| `python3` | `source.py` | `python:3.14-slim-trixie` | `python:3.14-slim-trixie` | Python 3.14 standard library only |
| `java` | `Main.java` | `eclipse-temurin:25.0.3+9-jdk` | `eclipse-temurin:25.0.3+9-jre` | Java 25 standard library only |
| `javascript` | `source.js` | `node:24-trixie-slim` | `node:24-trixie-slim` | Node.js 24 built-in modules only |
| `kotlin` | `Main.kt` | `eclipse-temurin:25.0.3+9-jdk` + `kotlin-compiler-2.3.0` (GitHub release) | `eclipse-temurin:25.0.3+9-jre` | Kotlin 2.3.0 / JVM standard library packaged into the produced jar |
| `fpc-pascal` | `source.pas` | `debian:trixie-slim` + `fp-compiler=3.2.2+dfsg-46` | `debian:trixie-slim` | Free Pascal 3.2.2 compiler/runtime |
| `go` | `source.go` | `golang:1.26.2-trixie` | `debian:trixie-slim` | Go 1.26 standard library only, single-file builds |
| `rust` | `source.rs` | `rust:1.96.1-trixie` | `debian:trixie-slim` + `libgcc-s1` | Rust 1.96 standard library only, single-file `rustc` builds |
| `c-sharp` | `source.cs` | `dotnet/sdk:10.0.301` | `dotnet/runtime:10.0.9` | .NET 10 base class library only |
| `haskell` | `source.hs` | `debian:trixie-slim` + `ghc=9.6.6-4` | `debian:trixie-slim` + `libgmp10` + `libffi8` + `libnuma1` | GHC 9.6.6, Haskell standard library (`base`, `Data.List`, `Data.Map`, etc.) |
| `lua` | `source.lua` | `debian:trixie-slim` + `lua-5.5.0` (source build) | `debian:trixie-slim` + `lua-5.5.0` (source build) | Lua 5.5 standard library only |
| `prolog` | `source.pl` | `debian:trixie-slim` + `swi-prolog-nox` 9.2.9+dfsg-1 | `debian:trixie-slim` + `swi-prolog-nox` 9.2.9+dfsg-1 | SWI-Prolog 9.2.9 standard library; entry point via `:- initialization(main, main).` |
| `fortran` | `source.f90` | `debian:trixie-slim` + `gfortran=4:14.2.0-1` | `debian:trixie-slim` + `libgfortran5` + `libquadmath0` + `libgcc-s1` | Fortran 2018 free-form, gfortran 14.2.0 |
| `swift` | `source.swift` | `swift:6.3.2` + Static Linux SDK (musl) | `debian:trixie-slim` | Swift 6.3 standard library only, single-file builds; statically linked binary |
| `ruby` | `source.rb` | `ruby:4.0-slim-trixie` | `ruby:4.0-slim-trixie` | Ruby 4.0 standard library only |
| `bash` | `source.sh` | `debian:trixie-slim` | `debian:trixie-slim` | Bash 5.2 built-ins and standard POSIX utilities included in the base image |
| `perl` | `source.pl` | `perl:5.42.2-slim-trixie` | `perl:5.42.2-slim-trixie` | Perl 5.42.2 core modules only |
| `scala` | `Main.scala` | `eclipse-temurin:25.0.3+9-jdk` + `scala3-3.3.8` (GitHub release) | `eclipse-temurin:25.0.3+9-jre` | Scala 3.3.8 LTS / Scala + JVM standard library sealed into the produced jar |
| `ocaml` | `source.ml` | `debian:trixie-slim` + `ocaml-nox=5.3.0-3` | `debian:trixie-slim` | OCaml 5.3.0 standard library only, native (`ocamlopt`) builds |
| `php` | `source.php` | `php:8.5.8-cli-trixie` | `php:8.5.8-cli-trixie` | PHP 8.5.8 standard library and bundled extensions only |
| `harbour` | `source.prg` | `debian:trixie-slim` + Harbour 3.2.1dev (source build) + `gcc` + `libc6-dev` | `debian:trixie-slim` | Clipper 5.x language via Harbour, Harbour core runtime library, NOCA `Noca*` stdin/stdout helpers |

## Pinned Image Families

| Image tag | Version family |
| --- | --- |
| `debian:trixie-slim` | Debian 13 (trixie) |
| `ruby:4.0-slim-trixie` | Ruby 4.0 on Debian trixie slim |
| `perl:5.42.2-slim-trixie` | Perl 5.42.2 on Debian trixie slim |
| `python:3.14-slim-trixie` | Python 3.14 on Debian trixie slim |
| `node:24-trixie-slim` | Node.js 24 on Debian trixie slim |
| `golang:1.26.2-trixie` | Go 1.26 on Debian trixie |
| `rust:1.96.1-trixie` | Rust 1.96 on Debian trixie |
| `eclipse-temurin:25-jdk` | Temurin JDK 25 |
| `eclipse-temurin:25-jre` | Temurin JRE 25 |
| `mcr.microsoft.com/dotnet/sdk:10.0` | .NET SDK 10 |
| `mcr.microsoft.com/dotnet/runtime:10.0` | .NET Runtime 10 |
| `ghc=9.6.6-4` (Debian trixie) | GHC 9.6.6 |
| `lua-5.5.0` (source build from lua.org) | Lua 5.5.0 |
| `swi-prolog-nox` 9.2.9+dfsg-1 (Debian trixie) | SWI-Prolog 9.2.9 |
| `gfortran=4:14.2.0-1` (Debian trixie) | gfortran 14.2.0 |
| `swift:6.3.2` | Swift 6.3.2 official Linux toolchain |
| `swift-6.3.2-RELEASE_static-linux-0.1.0` | Swift Static Linux SDK (musl) |
| `scala3-3.3.8` (GitHub release from scala/scala3) | Scala 3.3.8 LTS |
| `ocaml-nox=5.3.0-3` (Debian trixie) | OCaml 5.3.0 |
| `php:8.5.8-cli-trixie` | PHP 8.5.8 CLI on Debian trixie |
| Harbour commit `6deac9cf` (source build from harbour/core) | Harbour 3.2.1dev |

## Why Alpine Was Removed

NOCA previously used Alpine for several judge images. That kept image sizes low,
but it also introduced musl-specific runtime and filesystem differences that
made `isolate` execution less predictable, especially for interpreter-based
languages. Standardizing on Debian-family or other mainstream glibc-based
images reduces sandbox-specific path issues, keeps runtime loader behavior more
uniform, and simplifies the worker's runtime bind logic.

## Per-Language Notes

### C (`gcc-c17`)

C17 with GNU extensions enabled (`-std=gnu17`). The command explicitly
defines `_GNU_SOURCE` for glibc feature visibility.

- Compile command:
  - `gcc -std=gnu17 -O2 -D_GNU_SOURCE -o /sandbox/solution /sandbox/source.c -lm`
- Base image: `debian:trixie-slim`
- Available:
  - GCC 14.2.0 from Debian trixie
  - glibc headers and runtime
  - standard C library headers
  - math library via `-lm`
- Not available:
  - C++
  - `make`, `cmake`, or other build systems
  - third-party libraries beyond what the image packages already provide

### C++ (`gcc-cpp23`)

- Standard:
  - C++23 with GNU extensions enabled (`-std=gnu++23`)
- Compile command:
  - `g++ -std=gnu++23 -O2 -o /sandbox/solution /sandbox/source.cpp`
- Run command:
  - `/sandbox/solution`
- Base image: `debian:trixie-slim`
- Available:
  - GCC 14.2.0 from Debian trixie (`g++`)
  - libstdc++ from Debian trixie
  - glibc headers and runtime
  - standard C and C++ library headers
- Not available:
  - build systems such as `make` or `cmake`
  - third-party C++ libraries beyond what the image packages provide

### Python (`python3`)

- Compile step is only a syntax check:
  - `/usr/local/bin/python3 -m py_compile /sandbox/source.py`
- Run command:
  - `/usr/local/bin/python3 -u /sandbox/source.py`
- Base image: `python:3.14-slim-trixie`
- Available:
  - Python 3.14 standard library
- Not available:
  - `pip`
  - `setuptools`
  - third-party PyPI packages

### Python with PyPy (`pypy3`)

This separate language uses PyPy 8.0.1, implementing Python 3.12.15. The images
contain only PyPy; they do not install CPython. The existing `python3` option
continues to use CPython 3.14.

- Syntax check: `/usr/local/lib/pypy3/bin/pypy3 -m py_compile /sandbox/source.py`.
- Execution: `/usr/local/lib/pypy3/bin/pypy3 -u /sandbox/source.py`.
- Artifact: the original `.py` source, rather than generated bytecode.
- Base: digest-pinned Debian trixie slim, with the official Linux amd64 or
  arm64 PyPy archive verified against its pinned upstream SHA-256 checksum.
- Libraries: the bundled Python standard library; no third-party packages.
- JIT: enabled with upstream defaults. Each repetition starts a new process,
  including interpreter startup and JIT costs; there is no warm JIT shared
  between submissions or cases. Profiling defaults to three repetitions and
  a PID floor of 32, as for CPython. Measure time and memory separately for
  PyPy when configuring per-language limits.

The run image exposes the interpreter and bundled libraries through the
existing read-only `/usr`, `/lib`, `/lib64`, and `/etc` isolate bindings.
Interactive programs use unbuffered output; explicit `flush=True` remains
useful when sharing sources across runtimes.

Upstream sources: [downloads](https://pypy.org/download.html) and
[checksums](https://pypy.org/checksums.html).

### Java (`java`)

- Compile command uses `javac` from Temurin JDK 25.0.3+9 and packages a runnable jar.
- Run command:
  - `/opt/java/openjdk/bin/java -Xss64m -Xmx256m -jar /sandbox/solution.jar`
- Base image: `eclipse-temurin:25-jdk` / `eclipse-temurin:25-jre`
- Available:
  - Java 25 standard library
- Not available:
  - Maven
  - Gradle
  - external jars or dependency downloads

### JavaScript (`javascript`)

- Compile step is a syntax check only:
  - `node --check /sandbox/source.js`
- Run command:
  - `/usr/local/bin/node /sandbox/source.js`
- Base image: `node:24-trixie-slim`
- Available:
  - Node.js 24 built-in modules such as `fs`, `path`, `crypto`, `util`, `stream`
- Not available:
  - `npm install`
  - third-party npm packages

### Kotlin (`kotlin`)

- Compile command:
  - `kotlinc /sandbox/Main.kt -include-runtime -d /sandbox/solution.jar`
- Run command:
  - `/opt/java/openjdk/bin/java -Xss64m -Xmx256m -jar /sandbox/solution.jar`
- Pinned: `kotlin-compiler-2.3.0` installed from the official GitHub release tarball.
  The distro package (`kotlin=1.3.31`) is not used because it is dangerously outdated.
  2.3.0 is required for JDK 25 host-runtime compatibility.
- Available:
  - Kotlin 2.3.0 compiler (`kotlinc`)
  - Kotlin standard library bundled into the output jar by `-include-runtime`
  - Java 25 runtime
- Not available:
  - Gradle
  - Maven
  - external dependencies

### Pascal (`fpc-pascal`)

- Compile command:
  - `fpc -O2 -o/sandbox/solution /sandbox/source.pas`
- Run command:
  - `/sandbox/solution`
- Base image: `debian:trixie-slim`
- Available:
  - Free Pascal 3.2.2 compiler/runtime
- Not available:
  - Lazarus IDE libraries
  - third-party units beyond the FPC standard library

### Go (`go`)

- Compile command:
  - `go build -trimpath -ldflags=-s -w -o /sandbox/solution /sandbox/source.go`
- Run command:
  - `/sandbox/solution`
- Base images:
  - compile: `golang:1.26.2-trixie`
  - run: `debian:trixie-slim`
- Available:
  - Go 1.26 compiler and standard library at compile time
  - static binaries by default because `CGO_ENABLED=0`
- Not available:
  - multi-file modules
  - `go get` or dependency downloads
  - third-party modules

### Rust (`rust`)

- Compile command:
  - `rustc --edition=2024 -O -C debuginfo=0 -C panic=abort -o /sandbox/solution /sandbox/source.rs`
- Run command:
  - `/sandbox/solution`
- Base images:
  - compile: `rust:1.96.1-trixie`
  - run: `debian:trixie-slim`
- Available:
  - Rust 1.96 compiler and standard library at compile time
  - Rust 2024 edition
- Not available:
  - Cargo projects
  - crates.io downloads
  - third-party crates

### C# (`c-sharp`)

- The judge publishes the submitted `source.cs` directly as a .NET 10 file-based app
  (no generated `.csproj`); the target framework, output type, and assembly name
  (`solution`) are all derived from the source file plus `-p:` overrides on the
  `dotnet publish` command line.
- Any file-based app directive (`#:package`, `#:sdk`, `#:project`, `#:property`) at
  the top of the source is rejected before compilation: those directives could pull
  NuGet packages, switch SDKs (e.g. ASP.NET Core), or reference paths outside the
  sandbox, none of which fit the single-file, no-dependencies contract.
- Build flow:
  - `dotnet publish` in Release mode with `-p:PublishAot=false` (file-based apps
    default to Native AOT publishing, which this judge does not use)
  - package sources are cleared with a generated `NuGet.Config`
- Run command:
  - `/bin/sh -c 'rm -rf /sandbox/csharp-run && mkdir -p /sandbox/csharp-run && tar -xf /sandbox/solution.tar -C /sandbox/csharp-run && export DOTNET_EnableWriteXorExecute=0 && exec /usr/bin/dotnet /sandbox/csharp-run/solution.dll'`
- Base images: `dotnet/sdk:10.0` / `dotnet/runtime:10.0`
- Available:
  - .NET 10 SDK at compile time
  - .NET 10 runtime at run time
  - .NET base class library
- Not available:
  - external NuGet package restore
  - file-based app directives (`#:package`, `#:sdk`, `#:project`, `#:property`)
  - custom project files from contestants

### Haskell (`haskell`)

- Compile command:
  - `ghc -O2 -o /sandbox/solution /sandbox/source.hs`
- Run command:
  - `/sandbox/solution`
- Base image: `debian:trixie-slim`
- Available:
  - GHC 9.6.6 from Debian trixie
  - `libgmp10` and `libffi8` runtime libraries
  - GHC base libraries (`Prelude`, `Data.List`, `Data.Map`, `Data.Set`, `System.IO`, etc.)
- Not available:
  - Cabal or Stack
  - third-party Hackage packages

### Lua (`lua`)

- Compile step is a parse-only syntax check:
  - `/usr/local/bin/luac -p /sandbox/source.lua`
- Run command:
  - `/usr/local/bin/lua /sandbox/source.lua`
- Base image: `debian:trixie-slim`
- Pinned: `lua-5.5.0` built from the official lua.org source tarball with
  `make linux` (Debian trixie's `lua5.4` apt package tops out at 5.4.7). The
  build only needs `libc`/`libm`, both already present in the base image; the
  build toolchain itself is confined to a throwaway multi-stage builder and
  does not ship in either the compile or run image.
- Available:
  - Lua 5.5 standard library (`io`, `math`, `string`, `table`, `os`, etc.)
- Not available:
  - LuaRocks or third-party modules

### Prolog (`prolog`)

- Compile step is a syntax check (loads and immediately halts):
  - `/usr/bin/swipl -q --on-error=status -g halt -t halt /sandbox/source.pl`
- Run command:
  - `/usr/bin/swipl -q -O /sandbox/source.pl`
- Base image: `debian:trixie-slim`
- Available:
  - SWI-Prolog 9.2.9 standard library
- Not available:
  - SWI-Prolog GUI libraries (`xpce`)
  - third-party pack downloads
- **Entry-point contract**: the source file must contain `:- initialization(main, main).`
  so SWI-Prolog invokes `main/1` (the argument list) on startup.

### Fortran (`fortran`)

- Compile command:
  - `gfortran -O2 -std=f2018 -o /sandbox/solution /sandbox/source.f90`
- Run command:
  - `/sandbox/solution`
- Base image: `debian:trixie-slim`
- Available:
  - gfortran 14.2.0 from Debian trixie
  - `libgfortran5`, `libquadmath0`, `libgcc-s1` runtime libraries
  - Fortran 2018 standard (`-std=f2018`), free-form source (`source.f90`)
- Not available:
  - multi-file projects
  - third-party Fortran libraries beyond what the image packages provide

### Swift (`swift`)

- Compile: the single source file is wrapped in a throwaway SwiftPM package and built with
  `swift build -c release --swift-sdk "$(uname -m)-swift-linux-musl"`, then the product binary
  is copied to `/sandbox/solution`. (`--swift-sdk` is a SwiftPM selector; `swiftc` does not
  accept it, hence the package wrapper.)
- Run command:
  - `/sandbox/solution`
- Base image: compile `swift:6.3.2` with the Static Linux SDK (musl); run `debian:trixie-slim`
- Available:
  - Swift 6.3 compiler, standard library, and Foundation at compile time
  - statically linked (musl) binary, so the run image carries no Swift runtime and the
    sandbox needs no directory binds
- Not available:
  - third-party Swift Package Manager dependencies (no network at build time)

### Ruby (`ruby`)

- Compile step is a syntax check only:
  - `/usr/local/bin/ruby -c /sandbox/source.rb`
- Run command:
  - `/usr/local/bin/ruby /sandbox/source.rb`
- Base image: `ruby:4.0-slim-trixie` for both compile and run
- Available:
  - Ruby 4.0 interpreter and standard library
- Not available:
  - third-party gems or Bundler dependency installs

### Bash (`bash`)

- Compile step is a syntax check only:
  - `/bin/bash -n /sandbox/source.sh`
- Run command:
  - `/bin/bash /sandbox/source.sh`
- Base image: `debian:trixie-slim` for both compile and run
- Available:
  - Bash 5.2 built-ins
  - standard POSIX utilities included in the Debian slim base image
- Not available:
  - package installation during judging
  - non-standard shell tools beyond what the base image already includes

### Perl (`perl`)

- Compile step is a syntax check only:
  - `/usr/local/bin/perl -c /sandbox/source.pl`
- Run command:
  - `/usr/local/bin/perl /sandbox/source.pl`
- Base image: `perl:5.42.2-slim-trixie` for both compile and run
- Available:
  - Perl 5.42.2 interpreter and core modules
- Not available:
  - third-party CPAN modules (no network at build time)

### Scala (`scala`)

- Compile: `scalac` writes classes to `/sandbox/classes`, then the Scala runtime jars
  (`scala3-library_3`, `scala-library`) are unpacked alongside them and the whole tree is
  sealed into `/sandbox/solution.jar` with `jar cfe … Main`.
- Run command:
  - `/opt/java/openjdk/bin/java -Xss64m -Xmx256m -jar /sandbox/solution.jar`
- Base images: compile `eclipse-temurin:25-jdk` + Scala 3.3.8; run `eclipse-temurin:25-jre`
- Pinned: `scala3-3.3.8` (LTS) from the official `scala/scala3` GitHub release. Debian ships
  no Scala 3 package, and `scalac` is only a launcher over the jars in `lib/`.
- Because the runtime is folded into the jar, the run image is a plain JRE with no Scala
  installed — the same image shape Kotlin uses.
- The compile image sets `JAVA_OPTS=--sun-misc-unsafe-memory-access=allow`. Without it,
  `scala.runtime.LazyVals` triggers a JVM terminal-deprecation warning on stderr, which the
  judge would surface as compile-log noise on every successful submission.
- Available:
  - Scala 3.3.8 compiler (`scalac`) and standard library
  - Java 25 standard library
- Not available:
  - sbt, Mill, or Coursier
  - external dependencies
- **Entry-point contract**: the source file must define `object Main` with
  `def main(args: Array[String]): Unit`, because the jar's manifest entry point is `Main`.

### OCaml (`ocaml`)

- Compile command:
  - `ocamlopt -o /sandbox/solution /sandbox/source.ml`
- Run command:
  - `/sandbox/solution`
- Base images: compile `debian:trixie-slim` + OCaml 5.3.0; run `debian:trixie-slim`
- Pinned: `ocaml-nox=5.3.0-3` from Debian trixie. This replaced a source build of 4.14.4
  that existed only because bookworm's `ocaml` package is 4.13.1; bootstrapping the
  compiler under QEMU on `linux/arm64` dominated the language-image workflow's runtime.
  The compile image still keeps `gcc` and `binutils`: `ocamlopt` shells out to the
  assembler and linker at judge time.
- Native compilation (`ocamlopt`), not bytecode (`ocamlc`), so the artifact is an ordinary
  binary, the run image carries no OCaml runtime, and the sandbox needs no directory binds —
  the same model as Go and Rust.
- Available:
  - OCaml 5.3.0 native compiler and standard library (`List`, `Array`, `Hashtbl`, `Printf`,
    `Scanf`, etc.)
- Not available:
  - opam, dune, or third-party packages
  - `-O2` and the other flambda optimizer flags (this is a stock, non-flambda build)

### PHP (`php`)

- Compile step is a syntax check only:
  - `/usr/local/bin/php -l /sandbox/source.php`
- Run command:
  - `/usr/local/bin/php /sandbox/source.php`
- Base image: `php:8.5.8-cli-trixie` for both compile and run
- Available:
  - PHP 8.5.8 CLI interpreter, standard library, and the extensions bundled in the official image
- Not available:
  - Composer or third-party packages
  - PECL extensions beyond those already compiled into the image
- **Opening-tag contract**: begin the file with `<?php`, with nothing before it.

  PHP is a templating language, so a file starts in *output* mode, not code mode: everything
  outside `<?php … ?>` is echoed verbatim. `<?php` is the switch into code mode. A file without it
  does not run at all — it simply prints its own source. A stray blank line, BOM, or comment before
  the tag is likewise prepended to the program's output.

  The closing `?>` switches back to output mode, which a contest solution never needs, and
  end-of-file ends code mode implicitly — so open the file with the tag and never close it.
  - A leading `#!` shebang line is the one tolerated exception — the CLI SAPI strips it — and `<?=`
    is also a valid opening tag.
  - `php -l` does **not** catch any of this. A file with no PHP tag at all passes the syntax check
    and then simply echoes itself, so the failure surfaces as a wrong answer, never as a
    compile error.
  - If you do close the tag anyway, PHP swallows exactly one newline immediately after `?>`;
    anything else (a second newline, or trailing spaces) becomes trailing output and can fail a
    strict comparison. This is the trap that omitting the tag avoids.
  - A `?>` written inside a `//` or `#` one-line comment **also** ends code mode — the rest of
    that line and every following line are then echoed as text. A `?>` inside a `/* … */` block
    comment is safe. This too passes `php -l`, so avoid writing a closing tag even in prose.

### Clipper (`harbour`)

- Compile command:
  - `/opt/harbour/bin/hbmk2 -static -gtcgi -quiet -q0 -L/opt/noca-harbour/lib -lnocaio -o/sandbox/solution /sandbox/source.prg`
- Run command:
  - `/sandbox/solution`
- Base images: compile `debian:trixie-slim` + Harbour + `gcc` + `libc6-dev`; run `debian:trixie-slim`
- Pinned: Harbour commit `6deac9cf3ad977ae829e5bca543d553b92dd4b6d` from `harbour/core`
  (`HARBOUR_COMMIT` in the compile Dockerfile). Harbour is the maintained open-source
  Clipper-compatible compiler. Debian does not package it and upstream has tagged no release
  since 3.0.0 (2011), so the builder stage compiles the pinned commit without the contrib
  libraries.
- `hbmk2` translates the program to C and calls `gcc`, which is why the compile image keeps
  `gcc` and `libc6-dev`. The Harbour runtime is linked statically: the binary needs only glibc
  and libm, so the run image carries no Harbour files and the sandbox needs no directory binds.
- `-gtcgi` selects the plain stdout terminal driver; `-quiet -q0` keep the hbmk2 and compiler
  banners out of the compile log.
- The first function or procedure in the file is the entry point (conventionally `Main()`).
- **Standard I/O contract**: use the `Noca*` functions, not Clipper's console commands.

  `ACCEPT` and `INPUT` read the keyboard through the terminal driver, so they never see the
  piped test input (they return empty, or hang until the time limit). `?` and `??` write the
  line break *before* the value and pad numbers to ten columns. The judge therefore links
  `nocaio` into every submission (source:
  `containers/languages/harbour/compile/nocaio.prg`), with nothing to declare or include:

  | Function | Returns / does |
  | --- | --- |
  | `NocaReadLine()` | next line without its line break (`CR LF` or `LF`), or `NIL` at end of input |
  | `NocaReadToken()` | next whitespace-separated token, across line breaks, or `NIL` at end of input |
  | `NocaReadNum()` | `Val()` of the next token, or `NIL` at end of input |
  | `NocaWrite( ... )` | writes the values separated by one space; numbers without padding |
  | `NocaWriteLn( ... )` | same as `NocaWrite()`, then a line break |

  - Output goes straight to the file descriptor, unbuffered: no flush is needed, interactive
    problems work as is, and the order is kept when mixed with `OutStd()` and `OutErr()`.
  - Numbers print through `hb_ntos()`, so computed decimals follow `SET DECIMALS` (default 2:
    `1 / 3` prints `0.33`). Use `Str()` or `Transform()` for an exact format.
  - Input is read in 64 KiB blocks, each copied and searched once, so cost is linear even for
    a single line or token of many MiB (40 MiB reads in about 0.2 s). Reading one million
    numbers with `NocaReadNum()` takes under 1 s.
  - `nocaio` also replaces the default error handler, which with no terminal prints each
    fatal error through `Alert()` onto stdout. The replacement keeps the same rules (division
    by zero yields 0) but writes the message and call stack only to stderr, then exits with
    code 1. A program may still install its own with `ErrorBlock()`.
- Available:
  - The Clipper 5.x language and the Harbour core runtime library (strings, arrays, hashes,
    `hb_bit*()`, dates, codeblocks, etc.)
- Not available:
  - `ACCEPT`, `INPUT`, `?`/`??` for judged I/O (see above); full-screen commands
    (`@ ... SAY/GET`, `READ`) have no screen to draw on
  - Harbour contrib libraries and third-party libraries

## Practical Guidance For Teams

- If your solution needs a third-party package manager, assume it will not work.
- Prefer standard-library-only solutions.
- For JavaScript, rely only on Node built-ins.
- For Go and Rust, submit a single source file and rely only on the standard library.
- For C#, rely only on assemblies that ship with .NET 10.
- For Java and Kotlin, rely only on the JDK/JRE standard libraries bundled with the image.
- For Prolog, end your source file with `:- initialization(main, main).` where `main(_)` is your entry predicate.
- For Fortran, use free-form source layout (`.f90`) and target the Fortran 2018 standard.
- For Swift, submit a single source file and rely only on the standard library.
- For Ruby, rely only on the standard library bundled with Ruby 4.0.
- For Bash, rely on Bash built-ins and standard POSIX utilities from the base image.
- For Perl, rely only on the core modules bundled with the interpreter (no CPAN).
- For Scala, define `object Main` with a `def main(args: Array[String]): Unit` entry point, and rely only on the Scala and JDK standard libraries.
- For OCaml, submit a single `.ml` file and rely only on the standard library; the compiler is a stock (non-flambda) build, so flambda flags like `-O2` do not apply.
- For PHP, let nothing precede the opening `<?php` tag (anything before it is echoed into your output, and `php -l` will not warn you), omit the closing `?>`, and rely only on the standard library and the extensions bundled in the official image (no Composer).
- For Clipper, read with `NocaReadLine()`, `NocaReadToken()` or `NocaReadNum()` and write with `NocaWrite()` / `NocaWriteLn()`; `ACCEPT`, `INPUT` and `?` do not work with piped input and output.

## Updating existing language registries

The commands above are seed defaults. On an initialized installation, run:

```bash
uv run python scripts/bootstrap_languages.py
```

This synchronizes the entire seeded registry: it inserts missing languages,
updates all seeded fields of existing languages (overwriting customizations),
and deactivates obsolete entries. Restart autojudge after synchronization so
workers reload the stored commands. See
[Language registry rows](BUILD.md#language-registry-rows).

Switching C and C++ to GNU dialects keeps the same GCC binaries and images,
but can change generated-code performance. Follow the deployment guidance
in that section and rerun Auto-Limit profiling for affected C/C++ problems.
Synchronizing languages does not update stored problem limits.
