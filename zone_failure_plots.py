"""Regenerate the four main zone-failure figures with Matplotlib."""
import csv
import re
from collections import defaultdict
from pathlib import Path
from statistics import fmean

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.ticker import EngFormatter, FuncFormatter, MaxNLocator


ROOT = Path(__file__).resolve().parent
PHASES = {'healthy': 'Before failure', 'kill': 'Stop transition', 'outage': 'Outage window',
          'start': 'Restart transition', 'recovery': 'Recovery window'}
MODES = {'control': ('Healthy control', '#567186', 'o', -.15),
         'outage': ('Zone outage', '#B54623', 'D', .15)}
OPERATIONS = {'A': ('read', 'update'), 'B': ('read', 'update'), 'C': ('read',)}
EXCLUDED = (4, 'A', 3, 'outage')
PLOT_BATCHES = ('20261128-230512', '20261129-152218', '20261129-214217', '20261130-202049')


def read_csv(path):
    with path.open(newline='', encoding='utf-8-sig') as file:
        return list(csv.DictReader(file))


def load_data():
    data = {}
    results = ROOT / 'results/zone_failure'
    reports = sorted(
        report
        for batch in PLOT_BATCHES
        for pattern in (f'{batch}/*/phases.csv', f'config [1-6]/{batch}/*/phases.csv')
        for report in results.glob(pattern)
    )
    for report in reports:
        config, mix, repeat, mode = re.fullmatch(
            r'cfg([1-6])_([ABC])_r([123])_(control|outage)', report.parent.name).groups()
        key = int(config), mix, int(repeat), mode
        rows = {row['phase']: row for row in read_csv(report)}
        assert list(rows) == list(PHASES) and key not in data, key
        if key == EXCLUDED:
            assert float(rows['outage']['end_s']) - float(rows['outage']['start_s']) > 3000
            continue

        latency = defaultdict(list)
        for interval in read_csv(report.with_name('intervals.csv')):
            rate = float(interval['ops_per_sec'])
            if interval['phase'] in PHASES and rate > 0:
                latency[interval['phase'], interval['operation']].append((float(interval['p99_ms']), rate))

        data[key] = {}
        for phase, row in rows.items():
            metrics = {
                'cost': 1000 * float(row['estimated_cost_usd']),
                'normalized': float(row['cost_per_million_ops_usd']) if row['cost_per_million_ops_usd'] else None,
                'throughput': float(row['sampled_ops_per_sec']) if row['sampled_ops_per_sec'] else None,
            }
            for operation in OPERATIONS[mix]:
                samples = latency[phase, operation]
                metrics[operation] = (sum(p99 * rate for p99, rate in samples) / sum(rate for _, rate in samples)
                                      if samples else None)
            data[key][phase] = metrics
    assert len(data) == 95
    return data


def plot(data, output, filename, title, unit, measures, description, note, log_scale=False):
    fig, axes = plt.subplots(len(measures), len(PHASES), sharex=True, sharey=True,
                             figsize=(16, 2.3 * len(measures) + 2.1), squeeze=False)
    height = fig.get_figheight()
    fig.subplots_adjust(left=.095, right=.983, top=1 - 1.43 / height,
                        bottom=.94 / height, hspace=.39, wspace=.10)
    fig.text(.045, 1 - .40 / height, title, fontsize=22, weight='bold', va='center')
    fig.text(.045, 1 - .73 / height, description, fontsize=10, color='#415468')
    handles = [Line2D([], [], color=color, marker=marker, linestyle='', label=label, markersize=6)
               for label, color, marker, _ in MODES.values()]
    handles.append(Line2D([], [], color='#5A6672', marker='x', linestyle='', label='Unavailable', markersize=6))
    fig.legend(handles=handles, bbox_to_anchor=(.04, 1 - .81 / height), loc='upper left',
               ncols=3, frameon=False, fontsize=9, columnspacing=2)
    fig.text(.045, .43 / height, note, fontsize=9, color='#415468')
    fig.text(.045, .22 / height,
             'Config 5 ran workload C only. Config 4 / A / outage repeat 3 was excluded after a 51-minute outage.',
             fontsize=9, color='#415468')
    all_values = []
    for row_index, (mix, metric, row_label) in enumerate(measures):
        for col, (phase, phase_label) in enumerate(PHASES.items()):
            ax = axes[row_index, col]
            ax.set_axisbelow(True)
            ax.grid(axis='y', color='#E0E7EC', linewidth=.7)
            ax.spines[['top', 'right']].set_visible(False)
            ax.tick_params(axis='both', labelsize=8, length=0, pad=5)
            ax.tick_params(axis='x', labelbottom=True)
            ax.set_xlim(.5, 6.5)
            ax.set_xticks(range(1, 7))
            ax.set_xlabel('Configuration', fontsize=9, labelpad=3)
            if row_index == 0:
                ax.set_title(phase_label, fontsize=11, weight='bold', pad=9)
            if col == 0:
                ax.set_ylabel(f'{row_label}\n{unit}', fontsize=9, labelpad=6)
            for mode, (_, color, marker, offset) in MODES.items():
                for config in range(1, 7):
                    cases = [data[config, mix, repeat, mode][phase][metric]
                             for repeat in range(1, 4) if (config, mix, repeat, mode) in data]
                    if not cases:
                        continue
                    values = [value for value in cases if value is not None and (not log_scale or value > 0)]
                    x = config + offset
                    if not values:
                        ax.plot(x, .045, 'x', color=color, markersize=5, transform=ax.get_xaxis_transform())
                        continue
                    y = fmean(values)
                    all_values.extend(values)
                    ax.errorbar(x, y, yerr=[[y - min(values)], [max(values) - y]], fmt=marker, color=color,
                                markersize=4.8, elinewidth=1, capsize=2, zorder=3)
                    if len(values) < 3:
                        ax.annotate(str(len(values)), (x, max(values)), xytext=(0, 6), textcoords='offset points',
                                    ha='center', fontsize=7, color=color)
    axis = axes[0, 0]
    formatter = FuncFormatter(lambda value, _: f'{value:g}')
    if log_scale:
        axis.set_yscale('log')
        axis.set_ylim(min(all_values) / 1.2, max(all_values) * 1.45)
    elif filename == 'cost_per_million_operations':
        axis.set_yscale('symlog', linthresh=.01)
        axis.set_ylim(-.002, 30)
        axis.set_yticks([0, .01, .1, 1, 10])
    else:
        maximum = max(all_values)
        axis.set_ylim(-.035 * maximum, 1.13 * maximum)
        axis.yaxis.set_major_locator(MaxNLocator(4, min_n_ticks=3))
    axis.yaxis.set_major_formatter(EngFormatter() if filename == 'throughput' else formatter)
    fig.savefig(output / f'{filename}.png', dpi=185)
    plt.close(fig)


def by_mix(metric):
    return [(mix, metric, f'Workload {mix}') for mix in OPERATIONS]


def main(output=ROOT / 'results/figures/zone_failure'):
    data = load_data()
    output.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({'font.family': 'DejaVu Sans', 'text.color': '#1B2B3A',
                         'axes.labelcolor': '#253749', 'xtick.color': '#3E5062',
                         'ytick.color': '#3E5062', 'axes.edgecolor': '#B4BFC8',
                         'figure.facecolor': '#F6F8FA', 'axes.facecolor': 'white'})
    common = 'Points show repeat means. Whiskers show the repeat range. Numbers indicate fewer than three valid values.'
    plot(data, output, 'transfer_cost', 'Estimated transfer cost by phase', 'milli-USD', by_mix('cost'),
         'All six CockroachDB configurations under zone outage and healthy control. 1 milli-USD = $0.001.', common)
    plot(data, output, 'cost_per_million_operations', 'Estimated transfer cost per million operations',
         'USD per million ops', by_mix('normalized'),
         'Each repeat uses its estimated successful operations and measured transfer bytes. The axis is logarithmic above $0.01.',
         common + ' Zero successful operations leave the cost rate undefined.')
    plot(data, output, 'throughput', 'Successful throughput by phase', 'ops / second', by_mix('throughput'),
         'One continuous YCSB workload spans the outage and recovery. Controls follow the same sampling schedule.', common)
    plot(data, output, 'latency', 'YCSB tail latency by phase', 'p99 (ms, log scale)',
         [(mix, op, f'{mix} / {op}s') for mix, ops in OPERATIONS.items() for op in ops],
         'For each repeat, one-second p99 values are weighted by successful operation count within each phase.',
         common + ' A phase without successful samples has no latency estimate.', log_scale=True)


if __name__ == '__main__':
    main()
