FROM python:3.15-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py state.py auth.py store.py views.py templates.py boxes.py auto_promote.py promote_backfill.py evaluation.py evaluate.py replay_sampling.py tuning_dataset.py tuning_report.py trace_cache.py trace_evaluate.py trace_analyze.py discord_edit.py label_format.py migrate_cards.py cleanup_cards.py scan_old_cards.py migrate_multi_difficulty.py posting_heatmap.py nightly_window.py test_nightly_window.py nightly_report_site.py test_nightly_report_site.py nightly_publish.py test_nightly_publish.py dataset_export.py test_dataset_export.py ./

EXPOSE 53750
CMD ["python", "app.py"]
