# Part 2: statistics

Each answer below comes from a closed-form derivation. [`stats/simulate.py`](stats/simulate.py) computes every answer to machine precision and checks it with a Monte Carlo simulation. All times are in milliseconds.

## Answers

| | 100 requests | 10,000 requests |
| --- | --- | --- |
| p95 without duplicates | 1399.821 ms | 1399.998 ms |
| p95 with duplicates | 1399.686 ms | 1399.997 ms |
| Improvement | 0.134 ms | 0.001 ms |

Each improvement is computed before rounding. To six decimals, $1399.820520 - 1399.686401 = 0.134119$ ms and $1399.998205 - 1399.996858 = 0.001346$ ms.

The percentages are the same at both batch sizes.

| Event | Denominator | Probability | Percentage |
| --- | --- | --- | --- |
| A duplicate is started | all original requests | 4/7 | 57.143% |
| The duplicate finishes first | all original requests | 9/98 | 9.184% |
| The duplicate finishes first | original requests that get a duplicate | 9/56 | 16.071% |

## The model

The original preprocessing run of request $i$ takes $T_i \sim \mathrm{Uniform}(50, 400)$, independently of every other request. Its result is ready at time $C_i$. The GPU starts when the last result is ready and runs for 1000 ms, so a batch of $n$ requests has latency

$$L = \max_i C_i + 1000.$$

The $C_i$ are independent and identically distributed. The slowest one is done by time $t$ exactly when every one is done by $t$, so

$$P(\max_i C_i \le t) = P(C \le t)^n = \bigl(1 - S(t)\bigr)^n,$$

where $S(t) = P(C > t)$ is the chance that one request is still preprocessing at time $t$. Call $t_{95}$ the time that makes this equal 0.95. The p95 batch latency is $1000 + t_{95}$, and $t_{95}$ solves

$$S(t_{95}) = 1 - 0.95^{1/n}.$$

Call the right side $s$. For 100 requests, $s = 5.128014 \times 10^{-4}$. For 10,000 requests, $s = 5.129316 \times 10^{-6}$.

## Level 1: baseline

Without duplicates $C = T$, so $S(t) = (400 - t)/350$ for $50 \le t \le 400$. The batch completion time has the distribution

$$P(\max_i T_i \le t) = \left(\frac{t - 50}{350}\right)^n, \qquad 50 \le t \le 400,$$

and $P(L \le x) = \bigl((x - 1050)/350\bigr)^n$ for $1050 \le x \le 1400$. Setting it to 0.95 gives

$$t_{95} = 50 + 350 \cdot 0.95^{1/n}, \qquad \text{p95} = 1000 + t_{95} = 1050 + 350 \cdot 0.95^{1/n}.$$

For 100 requests, $0.95^{1/100} = 0.99948720$, so the p95 batch latency is 1399.821 ms (1399.820520).

## Level 2: duplicates at 200 ms

A request with $T > 200$ is still running at 200 ms and gets one duplicate. The duplicate's duration $D \sim \mathrm{Uniform}(50, 400)$ counts from its own start at 200 ms, so it finishes at $200 + D$, uniform on $[250, 600]$. The request's result is ready at

```math
C = \begin{cases} T & \text{if } T \le 200, \\ \min(T,\ 200 + D) & \text{if } T > 200. \end{cases}
```

The later start means that no duplicate finishes before 250 ms. The survival function therefore has two pieces.

- Before 250 ms, no duplicate can have finished, so a request is still running exactly when its original is. $S(t) = (400 - t)/350$.
- From 250 ms to 400 ms, a request is still running exactly when both copies are. $T$ and $D$ are independent, so $S(t) = \frac{400 - t}{350} \cdot \frac{600 - t}{350}$.

### New p95 and improvement

$S(250) = 3/7$, far above $s$, so $t_{95}$ lies in the second piece. Call 400 ms the ceiling. It is the latest time an original can finish, and so the latest any request completes. Write $u = 400 - t_{95}$ for the gap between $t_{95}$ and the ceiling. The equation $S(t_{95}) = s$ becomes $u(u + 200) = 350^2 s$, a quadratic with the positive root

$$u = \sqrt{100^2 + 350^2 s} - 100.$$

For 100 requests, $u = 0.313599$ ms. The p95 with duplicates is $1000 + t_{95} = 1400 - u$, which is 1399.686 ms (1399.686401). Level 1 has $u = 350 s = 0.179480$ ms, so duplicates improve the p95 by 0.134 ms (0.134119).

### Percentages

Every original still running at 200 ms gets a duplicate:

$$P(T > 200) = \frac{400 - 200}{350} = \frac{4}{7}.$$

So 57.143% of all original requests get a duplicate.

The duplicate finishes first when $200 + D < T$. Because $D \ge 50$, that needs $T > 250$. Conditioning on $T = t$:

$$P(200 + D < T) = \int_{250}^{400} P(D < t - 200)\,\frac{dt}{350} = \int_{250}^{400} \frac{t - 250}{350^2}\,dt = \frac{150^2}{2 \cdot 350^2} = \frac{9}{98}.$$

So the duplicate finishes first for 9.184% of all original requests. Ties have probability zero.

Among requests that get a duplicate:

$$P(200 + D < T \mid T > 200) = \frac{9/98}{4/7} = \frac{9}{56}.$$

So the duplicate finishes first for 16.071% of the original requests that get a duplicate.

## Level 3: 10,000 requests

### p95 with and without duplicates

The same equations with $s = 5.129316 \times 10^{-6}$ give the following results.

- Without duplicates, $u = 350 s = 0.001795$ ms and the p95 is 1399.998 ms (1399.998205).
- With duplicates, $u = 0.003142$ ms and the p95 is 1399.997 ms (1399.996858).
- The improvement is 0.001 ms (0.001346).

### The percentages do not change

Each percentage is a probability about one request. It depends on $T$, $D$, and the 200 ms launch time, and not on how many other requests share the batch. The simulation below measures the same three values at both batch sizes.

### Batch size and the benefit

For small $S$, $(1 - S)^n \approx e^{-nS}$, so $t_{95}$ is where $n \cdot S(t_{95}) = -\ln 0.95 = 0.0513$. At time $t_{95}$, the expected number of requests still preprocessing is 0.0513. As $n$ grows, $t_{95}$ moves toward the ceiling.

Near 400 ms, a request is still running exactly when both copies are. A duplicate is still running at 400 ms with probability $P(D > 200) = 4/7$, so near 400 ms the duplicate finishes first 3/7 of the time. Duplicates therefore multiply the tail near the ceiling by 4/7, and the gap $u$ between $t_{95}$ and the ceiling grows by a factor of 7/4.

- Without duplicates, the gap is $350 \cdot 0.0513 / n = 17.95/n$ ms.
- With duplicates, the gap is $(7/4) \cdot 17.95/n = 31.42/n$ ms.
- The gain is the difference, $13.46/n$ ms.

A bigger batch has more originals that finish close to 400 ms. Each of those keeps its request running that long whenever its duplicate takes more than 200 ms, which has probability 4/7. So with or without duplicates, the batch waits until close to 400 ms. Duplicates change only how close, and that distance shrinks as $1/n$. The script's exact values show the trend.

| Requests per batch | p95 without duplicates | p95 with duplicates | Gain |
| ---: | ---: | ---: | ---: |
| 1 | 1382.500 ms | 1373.016 ms | 9.484 ms |
| 10 | 1398.209 ms | 1396.914 ms | 1.295 ms |
| 100 | 1399.821 ms | 1399.686 ms | 0.134 ms |
| 1,000 | 1399.982 ms | 1399.969 ms | 0.013 ms |
| 10,000 | 1399.998 ms | 1399.997 ms | 0.001 ms |

### Recommendation

I would not implement duplicates for this workload.

- The gain is 0.134 ms on a 1,400 ms batch at 100 requests, which is 0.0096%. At 10,000 requests it is 0.001 ms.
- Duplicates start a second preprocessing run for 57.143% of requests. The model treats that CPU as free. On real hardware the duplicates share cores with the originals. A slowdown of 0.134 ms on the slowest original, 0.034% of a 400 ms run, cancels the whole gain at 100 requests.
- Near 400 ms the duplicate finishes first 3/7 of the time, which stretches the gap between $t_{95}$ and the ceiling by a factor of 7/4. That gap is only $17.95/n$ ms without duplicates, which is 0.180 ms at 100 requests.

I would revisit the decision if measured preprocessing times had a long tail, where a request still running at 200 ms often runs for seconds. A fresh copy would then cut the batch's wait by far more than a fraction of a millisecond.

## Simulation

The simulation checks every exact value above. Run it from the repo root. If you have no virtual environment with numpy yet, run the first line to create one.

```
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python stats/simulate.py --batches 100000 --seed 2026
```

Those are the defaults, so `.venv/bin/python stats/simulate.py` runs the same thing. It takes about 17 s on a 4-core Linux container with Python 3.13 and numpy 2.5.5. The 10,000-request batches take almost all of that time.

### Method

- For each batch, the script draws $n$ original times $T$ and $n$ duplicate durations $D$ from numpy's default generator (PCG64), seeded with `--seed`. It forms $C$ as in the model and records $\max T + 1000$ and $\max C + 1000$. Both latencies use the same draws of $T$.
- It simulates one million requests at a time, so memory stays under 100 MB at either batch size.
- The p95 estimate is the $\lceil 0.95 B \rceil$-th smallest of the $B$ batch latencies.
- The 95% confidence interval is the distribution-free order-statistic interval. Let $K \sim \mathrm{Binomial}(B, 0.95)$ be the number of batch latencies at or below the true p95, and let $h = 1.96 \sqrt{B \cdot 0.95 \cdot 0.05}$. The interval runs from the order statistic at rank $\lfloor 0.95 B - h \rfloor$ to the one at rank $\lceil 0.95 B + h \rceil + 1$. It contains the true p95 exactly when $\lfloor 0.95 B - h \rfloor \le K \le \lceil 0.95 B + h \rceil$, which has probability slightly above 95% under the normal approximation to the binomial. That approximation is accurate here because $B \cdot 0.95 \cdot 0.05 = 4{,}750$.
- The gain range comes from the two p95 intervals. Its low end is the no-duplicate interval's low end minus the duplicate interval's high end. Its high end is the no-duplicate high end minus the duplicate low end. The range holds whenever both p95 intervals hold, so with probability at least 90%.
- Each percentage is a count over the denominator printed next to it. Its 95% interval is $\hat p \pm 1.96 \sqrt{\hat p (1 - \hat p)/m}$, where $m$ is that denominator.

### Precision

At 100,000 batches, the p95 intervals have half-widths of 0.0045 ms and 0.0082 ms at 100 requests, and 0.000049 ms and 0.000086 ms at 10,000 requests. The half-widths shrink as $1/n$ because the batch maximum's distance below 400 ms scales as $1/n$. The gain shrinks at the same rate, so the simulation resolves it equally well at both sizes. The gain ranges, $[0.119, 0.144]$ ms and $[0.00123, 0.00150]$ ms, exclude zero and contain the exact gains.

The half-widths also shrink as $1/\sqrt{B}$. At either size, the two p95 intervals start to separate at about 1,000 batches. At 100,000 batches, the two half-widths add up to about a tenth of the gain.

Every exact p95 and percentage lies inside its 95% interval. Each simulated percentage is within 0.02 percentage points of its exact value.

### Output

```
Closed form
        n  p95 no dup, ms   p95 dup, ms   gain, ms
        1     1382.500000   1373.015749   9.484251
       10     1398.209331   1396.913948   1.295383
      100     1399.820520   1399.686401   0.134119
    1,000     1399.982048   1399.968589   0.013459
   10,000     1399.998205   1399.996858   0.001346
  got a duplicate   4/7 = 57.143% of all originals
  duplicate first  9/98 =  9.184% of all originals
  duplicate first  9/56 = 16.071% of originals with a duplicate
Simulation, seed 2026
  n = 100: 100,000 batches, 10,000,000 originals
                        estimate  95% CI                             exact
    p95 no dup, ms   1399.823325  [1399.818559, 1399.827643]   1399.820520
    p95 dup, ms      1399.692657  [1399.683255, 1399.699751]   1399.686401
    gain, ms            0.130667  [0.118808, 0.144388]*           0.134119
    got a duplicate     57.1386%  [57.1079%, 57.1693%]            57.1429%  of 10,000,000 originals
    duplicate first      9.1738%  [9.1559%, 9.1917%]               9.1837%  of 10,000,000 originals
    duplicate first     16.0554%  [16.0253%, 16.0855%]            16.0714%  of 5,713,862 originals with a duplicate
    * holds whenever both p95 CIs hold, so with probability at least 90%
    exact p95s and shares inside their 95% CIs: yes
  n = 10,000: 100,000 batches, 1,000,000,000 originals
                        estimate  95% CI                             exact
    p95 no dup, ms   1399.998229  [1399.998186, 1399.998284]   1399.998205
    p95 dup, ms      1399.996863  [1399.996785, 1399.996956]   1399.996858
    gain, ms            0.001367  [0.001230, 0.001499]*           0.001346
    got a duplicate     57.1420%  [57.1389%, 57.1451%]            57.1429%  of 1,000,000,000 originals
    duplicate first      9.1830%  [9.1812%, 9.1848%]               9.1837%  of 1,000,000,000 originals
    duplicate first     16.0704%  [16.0674%, 16.0734%]            16.0714%  of 571,419,913 originals with a duplicate
    * holds whenever both p95 CIs hold, so with probability at least 90%
    exact p95s and shares inside their 95% CIs: yes
Run time 17.1 s
```
