"""Minimal synthetic input: no scientific data or external files are needed."""
import matplotlib.pyplot as plt
import numpy as np


def make_figure():
    x = np.linspace(0.0, 1.0, 80)
    fig, ax = plt.subplots(figsize=(4.8, 3.0))
    ax.plot(x, np.exp(-3.0 * x) * np.cos(8.0 * x), lw=0.8, label="response")
    ax.set(xlabel="Time (a.u.)", ylabel="Amplitude", title="Synthetic response")
    ax.legend(frameon=True)
    fig.tight_layout()
    return fig
