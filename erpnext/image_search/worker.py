"""
Image Search Worker
Background worker that processes image search jobs
"""

import json
import frappe
from frappe.utils import cint
from frappe.utils.background_jobs import enqueue
from typing import List, Dict
import time


def _batch_timeout(batch_size: int) -> int:
    """Seconds for one RQ job: each search can take 20s plus probing the result URLs."""
    return max(120, cint(batch_size) * 60)


class ImageSearchWorker:
    """Background worker that processes image search jobs"""

    def __init__(self):
        from erpnext.image_search.queue_manager import ImageSearchQueueManager
        from erpnext.image_search.search_service import ImageSearchService

        self.queue_manager = ImageSearchQueueManager()
        self.search_service = ImageSearchService()

    def start_worker(self):
        """Start processing jobs from the queue (one RQ job chain at a time)."""
        settings = frappe.get_single("Image Search Settings")
        batch_size = cint(settings.batch_size) or 1
        enqueue_image_search_batch(batch_size=batch_size)

    def process_job_batch(self, batch_size: int = 1):
        """Process a small batch so one hung search cannot stall the queue."""
        try:
            batch_size = max(1, min(int(batch_size or 1), 10))
        except (TypeError, ValueError):
            batch_size = 1

        jobs = self.queue_manager.get_next_batch(batch_size)
        print(f"image_search: picked {len(jobs)} job(s)", flush=True)
        frappe.logger().info(f"image_search: picked {len(jobs)} job(s)")

        if not jobs:
            return

        for i, job in enumerate(jobs):
            try:
                self.process_single_job(job)
            except Exception as e:
                print(f"image_search: job {job.get('name')} failed: {e}", flush=True)
                frappe.log_error(
                    title="Image Search Worker Error",
                    message=f"Error processing job {job.name}: {str(e)}"
                )
                self.queue_manager.mark_job_failed(job.name, str(e))
            if i < len(jobs) - 1:
                time.sleep(1)

        pending_count = frappe.db.count(
            "Product Image Search Job",
            {"status": ["in", ["Pending", "Retrying"]]}
        )
        print(f"image_search: {pending_count} remaining after batch", flush=True)

        if pending_count > 0:
            # No job_id/dedup here: this call runs while our own RQ job is still
            # STARTED under IMAGE_SEARCH_RQ_JOB_ID, so reusing that id with
            # deduplicate=True (as enqueue_image_search_batch does) would see
            # itself as already queued and silently drop the continuation.
            enqueue(
                "erpnext.image_search.worker.process_job_batch",
                queue="default",
                timeout=_batch_timeout(batch_size),
                is_async=True,
                batch_size=batch_size,
            )

    def process_single_job(self, job: Dict):
        """Process a single image search job"""
        job_name = job['name']

        self.queue_manager.mark_job_started(job_name)

        try:
            target = cint(job.get("target_count")) or 9
            # Request extra URLs — many search results 404 or block server fetches.
            fetch_count = max(target * 3, 24)

            images = self.search_service.search_images(
                query=job['search_query'],
                target_count=fetch_count,
            )

            # Save image candidates (skip URLs that cannot be downloaded server-side).
            saved_count = 0
            from erpnext.image_search.thumb import probe_image_url

            for image_data in images:
                if saved_count >= target:
                    break
                image_url = image_data.get("url")
                if not image_url:
                    continue
                if not probe_image_url(image_url):
                    thumb = image_data.get("thumbnail_url")
                    if thumb and thumb != image_url and probe_image_url(thumb):
                        image_data = {**image_data, "url": thumb}
                    else:
                        frappe.logger().info(
                            f"image_search: skip unreachable URL for {job_name}: {image_url[:120]}"
                        )
                        continue
                try:
                    self._save_image_candidate(
                        product_type=job['product_type'],
                        product_id=job['product_id'],
                        image_data=image_data,
                        rank=saved_count + 1
                    )
                    saved_count += 1
                except Exception as e:
                    frappe.log_error(
                        title="Image Search Worker - Save Error",
                        message=f"Error saving image candidate for {job_name}: {str(e)}"
                    )

            # Mark job as completed
            self.queue_manager.mark_job_completed(job_name, saved_count)

            # For rows missing an image, auto-select rank-1 candidate after successful search.
            if saved_count > 0:
                self._auto_apply_first_candidate_if_missing_image(
                    product_type=job['product_type'],
                    product_id=job['product_id'],
                )

            print(
                f"image_search: completed {job_name} ({job.get('product_name')}): {saved_count} images",
                flush=True,
            )
            frappe.logger().info(
                f"Completed job {job_name} for {job['product_name']}: {saved_count} images found"
            )

        except Exception as e:
            raise e

    def _save_image_candidate(self,
                             product_type: str,
                             product_id: str,
                             image_data: Dict,
                             rank: int):
        """Save an image candidate to the database"""
        candidate = frappe.get_doc({
            "doctype": "Product Image Candidate",
            "product_type": product_type,
            "product_id": product_id,
            "image_url": image_data.get('url'),
            "thumbnail_url": image_data.get('thumbnail_url'),
            "source": image_data['source'],
            "width": image_data.get('width'),
            "height": image_data.get('height'),
            "quality_score": image_data.get('quality_score', 0.5),
            "rank": rank,
            "metadata": json.dumps(image_data.get('metadata', {}))
        })

        if not candidate.image_url:
            raise ValueError("Candidate has no image_url")

        candidate.insert(ignore_permissions=True)
        frappe.db.commit()

    def _auto_apply_first_candidate_if_missing_image(self, product_type: str, product_id: str):
        """When product has no image, set rank-1 candidate as selected + primary image."""
        try:
            if product_type == "Item":
                current = frappe.db.get_value("Item", product_id, "image")
                if current:
                    return
            elif product_type == "Product Approval Queue":
                if not frappe.db.exists("DocType", "Product Approval Queue"):
                    return
                current = frappe.db.get_value("Product Approval Queue", product_id, "image")
                if current:
                    return
            else:
                return

            candidate = frappe.db.sql(
                """
                SELECT name, image_url
                FROM `tabProduct Image Candidate`
                WHERE product_type = %s AND product_id = %s
                ORDER BY rank ASC, creation ASC
                LIMIT 1
                """,
                (product_type, product_id),
                as_dict=True,
            )
            candidate = candidate[0] if candidate else None
            if not candidate or not candidate.get("image_url"):
                return

            frappe.db.sql(
                """
                UPDATE `tabProduct Image Candidate`
                SET is_selected = 0
                WHERE product_type = %s AND product_id = %s
                """,
                (product_type, product_id),
            )
            frappe.db.set_value("Product Image Candidate", candidate.name, "is_selected", 1)

            if product_type == "Item":
                frappe.db.set_value("Item", product_id, "image", candidate.image_url)
            else:
                frappe.db.set_value("Product Approval Queue", product_id, "image", candidate.image_url)

            frappe.db.commit()
        except Exception as exc:
            frappe.log_error(
                title="Image Search Worker - Auto Apply First Candidate",
                message=f"{product_type} {product_id}: {str(exc)}",
            )


# Module-level functions for enqueue

IMAGE_SEARCH_RQ_JOB_ID = "image_search_process_job_batch"


def enqueue_image_search_batch(batch_size: int = 1):
    """Enqueue at most one in-flight image-search RQ job."""
    enqueue(
        "erpnext.image_search.worker.process_job_batch",
        queue="default",
        timeout=_batch_timeout(batch_size),
        is_async=True,
        job_id=IMAGE_SEARCH_RQ_JOB_ID,
        deduplicate=True,
        batch_size=batch_size,
    )


def process_job_batch(batch_size=1):
    """Process a batch of image search jobs - callable by enqueue"""
    worker = ImageSearchWorker()
    worker.process_job_batch(batch_size)


def start_worker():
    """Start the image search worker - callable by enqueue"""
    worker = ImageSearchWorker()
    worker.start_worker()
