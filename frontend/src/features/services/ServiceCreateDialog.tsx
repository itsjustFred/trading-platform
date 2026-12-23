import { useState, type FormEvent } from "react";
import { Plus } from "lucide-react";

import { createService } from "../../api/client";
import { Modal } from "../../components/Modal";
import { useToast } from "../../components/toastContext";
import { describeError } from "../../lib/errorMessage";
import { Button, Field, FormSection, Input, Notice } from "../../ui";

export function ServiceCreateDialog({
  open,
  onClose,
  onCreated,
}: {
  open: boolean;
  onClose: () => void;
  onCreated: () => Promise<void>;
}) {
  const { showToast } = useToast();
  const [name, setName] = useState("");
  const [cron, setCron] = useState("0 0 * * 0");
  const [jobType, setJobType] = useState("weekly_data_refresh");
  const [submitting, setSubmitting] = useState(false);
  const [nameError, setNameError] = useState("");
  const [cronError, setCronError] = useState("");

  const reset = () => {
    setName("");
    setCron("0 0 * * 0");
    setJobType("weekly_data_refresh");
    setNameError("");
    setCronError("");
  };

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const trimmedName = name.trim();
    const trimmedCron = cron.trim();
    setNameError(trimmedName ? "" : "Name is required.");
    setCronError(trimmedCron ? "" : "Cron expression is required.");
    if (!trimmedName || !trimmedCron) return;

    setSubmitting(true);
    try {
      await createService({
        name: trimmedName,
        type: "scheduled_job",
        status: "stopped",
        config: { cron: trimmedCron, job_type: jobType.trim() || "scheduled_job" },
      });
      reset();
      onClose();
      await onCreated();
      showToast(`Scheduled job ${trimmedName} registered.`, "success");
    } catch (error) {
      showToast(describeError(error, "Could not create the scheduled job."), "error");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="Add scheduled job"
      description="Register a recurring job in the services registry. This does not start a process."
      footer={
        <>
          <Button variant="outline" onClick={onClose} disabled={submitting}>
            Cancel
          </Button>
          <Button
            type="submit"
            form="service-create-form"
            disabled={submitting}
            icon={<Plus className="h-3.5 w-3.5" />}
          >
            {submitting ? "Creating…" : "Create job"}
          </Button>
        </>
      }
    >
      <form id="service-create-form" onSubmit={handleSubmit} className="flex flex-col gap-4">
        <FormSection title="Job" description="The registry stores the schedule; a supervisor is still required to run it.">
          <Field label="Name" required help="A short, unique label for this job." error={nameError}>
            {(id) => (
              <Input
                id={id}
                value={name}
                onChange={(event) => setName(event.target.value)}
                placeholder="weekly_data_refresh"
                autoComplete="off"
              />
            )}
          </Field>
          <Field
            label="Cron expression"
            required
            help="Standard five-field cron, e.g. 0 0 * * 0 for Sundays at midnight."
            error={cronError}
          >
            {(id) => (
              <Input
                id={id}
                value={cron}
                onChange={(event) => setCron(event.target.value)}
                spellCheck={false}
              />
            )}
          </Field>
          <Field
            label="Job type"
            help="Optional label stored in the service config (default: scheduled_job)."
          >
            {(id) => (
              <Input
                id={id}
                value={jobType}
                onChange={(event) => setJobType(event.target.value)}
                spellCheck={false}
              />
            )}
          </Field>
        </FormSection>
        <Notice tone="warning">
          Discord bots are retired and cannot be created. The API rejects
          type discord_bot because nothing runs them.
        </Notice>
      </form>
    </Modal>
  );
}

