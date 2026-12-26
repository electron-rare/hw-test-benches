// Host copy of arm_sin_q15 from CMSIS-DSP,
// Source/FastMathFunctions/arm_sin_q15.c.
// Copyright (C) 2010-2021 ARM Limited or its affiliates. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Licensed under the Apache License, Version 2.0 (the "License"); you may not
// use this file except in compliance with the License. You may obtain a copy
// of the License at www.apache.org/licenses/LICENSE-2.0
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
// WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//
// Modified: the sine table is computed instead of listed, variables are
// renamed, and left shifts of signed values are written as multiplications.
#pragma once
#include <stdint.h>
#include <math.h>
typedef int16_t q15_t;
inline q15_t arm_sin_q15(q15_t x) {
  static int16_t table[513];
  if (!table[128])
    for (int i = 0; i < 513; i++)
      table[i] = (int16_t)fmin(32767.0, floor(sin(2 * M_PI * i / 512) * 32768 + 0.5));
  if (x < 0) x = (uint16_t)x + 0x8000;
  int32_t index = (uint32_t)x >> 6;
  q15_t fract = (x - (index << 6)) << 9;
  q15_t a = table[index], b = table[index + 1];
  q15_t v = (int32_t)(0x8000 - fract) * a >> 16;
  v = (q15_t)((((int32_t)v * 65536) + ((int32_t)fract * b)) >> 16);
  return v * 2;
}
