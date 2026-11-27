# Third-party notices

## RCAEval BARO

`backend/src/gala/baro_reference.py` adapts the single-column behavior of
RCAEval at commit `90b63a46ac1e969f1fa9015318b51e455c62f8c4`.
The fixed source is [baro.py](https://github.com/phamquiluan/RCAEval/blob/90b63a46ac1e969f1fa9015318b51e455c62f8c4/RCAEval/e2e/baro.py)
and [time_series.py](https://github.com/phamquiluan/RCAEval/blob/90b63a46ac1e969f1fa9015318b51e455c62f8c4/RCAEval/io/time_series.py).
The adapter supplies qualified 10-second bucket means per column, skips
missing buckets per column, and reduces column scores to service rankings in
GLIDE. It retains separate constant-column removal, the `_mem` division by
one million, normal-only RobustScaler fitting, and the signed maximum score.

MIT License

Copyright (c) 2024 Luan Pham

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

## GALA+ STRIX

`strix_engineering_v1` is an independent implementation of the formulas from
§3.1.2 of *GALA: Graph-Augmented LLM Agents for Root Cause Analysis and
Incident Response in Microservices* by Yifang Tian, Yaming Liu, Zichun Chong,
Zihang Huang, Yiran Li, and Hans-Arno Jacobsen. The
[paper](https://arxiv.org/html/2608.08968v1#S3.SS1.SSS2) is licensed under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). GLIDE adds its own
trace-quality checks, anomaly admission rules, and deterministic ties policy.
