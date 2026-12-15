# Third-party notices

arc2cra is MIT licensed (see `LICENSE`). It runs no third-party code. It uses only the Python
standard library. This file lists the outside work it draws on, and why.

## Chromium (BSD-3-Clause)

Where: the four schema files in `tests/fixtures/`:

- `arc_history_schema.sql`
- `cra_history_schema.sql`
- `arc_favicons_schema.sql`
- `cra_favicons_schema.sql`

These hold Chromium's database schema text (the `CREATE TABLE` and `CREATE INDEX` statements)
word for word. They were dumped from files that Chromium wrote. They hold no rows. The tests use
them to build empty databases with the real shape. Each file's second line names Chromium's licence
and points back to this file.

The tool itself also relies on facts about Chromium's file formats: table and column names,
schema version numbers, and what some values mean. Those facts come from reading Chromium's
source. No Chromium code is copied into the tool, and no Chromium code runs in it. The schema
text lives in the test fixtures only.

Chromium's licence:

```
// Copyright 2015 The Chromium Authors
//
// Redistribution and use in source and binary forms, with or without
// modification, are permitted provided that the following conditions are
// met:
//
//    * Redistributions of source code must retain the above copyright
// notice, this list of conditions and the following disclaimer.
//    * Redistributions in binary form must reproduce the above
// copyright notice, this list of conditions and the following disclaimer
// in the documentation and/or other materials provided with the
// distribution.
//    * Neither the name of Google LLC nor the names of its
// contributors may be used to endorse or promote products derived from
// this software without specific prior written permission.
//
// THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
// "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
// LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
// A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
// OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
// SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
// LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
// DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
// THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
// (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
// OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```

## Cra (MIT)

Cra is the browser this tool writes into: https://github.com/VictorKildahl/cra

No Cra code is copied into this tool. To write files that Cra can read, the tool reproduces
Cra's file formats: the shape of `archive.json`, `commandbar.json`, `settings.json` and
`keybindings.json`, the names of their keys and enum values, and the exact way Cra's JSON
encoder lays the bytes out. Those details were learnt by reading Cra's MIT-licensed source at
tags v0.1.71 and v1.0.0. Code comments cite Cra's files and line numbers as the evidence trail.
We credit Cra here, with its licence, because the tool leans on that work.

Cra's licence:

```
MIT License

Copyright (c) 2026 Victor Kildahl

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
