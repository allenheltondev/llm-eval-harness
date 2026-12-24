// Parity fixture for #126. Every expected value below was produced by
// server/nimbus/agentjobs/trajectory_export.py (the CLI engine) run on
// parityDocument, so this suite asserts that the browser engine in
// ../trajectoryExport.ts agrees with the CLI (UI versus CLI parity).
// Regenerate from the Python module; do not edit expected values by hand.

export interface ParityCase {
  kind: string
  name?: string
  criteria?: Record<string, unknown>
  base_url?: string
  document?: unknown
  payload?: unknown
  rc?: number
  stderr?: string
  expected: unknown
}

export const parityDocument: unknown = {
  "attempts": [
    {
      "identity": {
        "attempt_id": "run 1",
        "task_id": "task-9"
      },
      "source": "native_run",
      "events": [
        {
          "id": "e1",
          "type": "read",
          "path": "src/app.ts",
          "status": "ok"
        },
        {
          "id": "e2",
          "type": "edit",
          "path": "./src/app.ts",
          "status": "ok"
        },
        {
          "id": "e3",
          "type": "run",
          "target": "pytest tests/",
          "status": "failed",
          "error": "boom"
        },
        {
          "id": 7,
          "type": "read",
          "path": "docs/readme.md",
          "status": "ok"
        }
      ]
    },
    {
      "identity": {
        "attempt_id": "job/7 x",
        "task_id": "task-9"
      },
      "source": "updraft_job",
      "attachment": {
        "name": "trace.json",
        "content": "local-bytes"
      },
      "steps": [
        {
          "id": "s1",
          "kind": "read",
          "file": "src\\app.ts",
          "status": "ok"
        },
        {
          "id": "s2",
          "kind": "command",
          "target": "npm test",
          "status": "ok"
        },
        {
          "id": "s3",
          "kind": "edit",
          "path": "docs/readme.md",
          "status": "error",
          "error": "nope"
        }
      ]
    }
  ],
  "metrics": [
    {
      "metric": "tests_passed",
      "unit": "count",
      "left": 3,
      "right": 7,
      "delta": 4,
      "delta_percent": 133.33333333333331,
      "supporting_event_ids": {
        "left": [
          "e1",
          "e3",
          7
        ],
        "right": [
          "s2"
        ]
      },
      "source": {
        "left": "native",
        "right": "job"
      },
      "coverage": {
        "left": 0.5,
        "right": 0.25
      }
    },
    {
      "metric": "duration",
      "left": 2,
      "right": 3,
      "delta": 1,
      "delta_percent": null,
      "supporting_event_ids": {
        "left": [],
        "right": [
          "s1",
          "s3"
        ]
      }
    }
  ],
  "flags": [
    {
      "code": "different_task",
      "severity": "mismatch",
      "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
    },
    "plain flag"
  ]
}

export const parityCases: ParityCase[] = [
  {
    "kind": "filter",
    "name": "action type",
    "criteria": {
      "action_types": [
        "read"
      ]
    },
    "expected": {
      "attempts": [
        {
          "identity": {
            "attempt_id": "run 1",
            "task_id": "task-9"
          },
          "source": "native_run",
          "events": [
            {
              "id": "e1",
              "type": "read",
              "path": "src/app.ts",
              "status": "ok"
            },
            {
              "id": 7,
              "type": "read",
              "path": "docs/readme.md",
              "status": "ok"
            }
          ]
        },
        {
          "identity": {
            "attempt_id": "job/7 x",
            "task_id": "task-9"
          },
          "source": "updraft_job",
          "attachment": {
            "name": "trace.json",
            "content": "local-bytes"
          },
          "steps": [
            {
              "id": "s1",
              "kind": "read",
              "file": "src\\app.ts",
              "status": "ok"
            }
          ]
        }
      ],
      "metrics": [
        {
          "metric": "tests_passed",
          "unit": "count",
          "left": 3,
          "right": 7,
          "delta": 4,
          "delta_percent": 133.33333333333331,
          "supporting_event_ids": {
            "left": [
              "e1",
              7
            ],
            "right": []
          },
          "source": {
            "left": "native",
            "right": "job"
          },
          "coverage": {
            "left": 0.5,
            "right": 0.25
          },
          "supporting_counts": {
            "left": {
              "filtered": 2,
              "total": 3
            },
            "right": {
              "filtered": 0,
              "total": 1
            }
          }
        },
        {
          "metric": "duration",
          "left": 2,
          "right": 3,
          "delta": 1,
          "delta_percent": null,
          "supporting_event_ids": {
            "left": [],
            "right": [
              "s1"
            ]
          },
          "supporting_counts": {
            "left": {
              "filtered": 0,
              "total": 0
            },
            "right": {
              "filtered": 1,
              "total": 2
            }
          }
        }
      ],
      "flags": [
        {
          "code": "different_task",
          "severity": "mismatch",
          "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
        },
        "plain flag"
      ],
      "counts": {
        "left": {
          "filtered": 2,
          "total": 4
        },
        "right": {
          "filtered": 1,
          "total": 3
        }
      },
      "filters": {
        "action_types": [
          "read"
        ],
        "file": null,
        "errors_only": false
      }
    }
  },
  {
    "kind": "filter",
    "name": "bare string type",
    "criteria": {
      "action_types": "edit"
    },
    "expected": {
      "attempts": [
        {
          "identity": {
            "attempt_id": "run 1",
            "task_id": "task-9"
          },
          "source": "native_run",
          "events": [
            {
              "id": "e2",
              "type": "edit",
              "path": "./src/app.ts",
              "status": "ok"
            }
          ]
        },
        {
          "identity": {
            "attempt_id": "job/7 x",
            "task_id": "task-9"
          },
          "source": "updraft_job",
          "attachment": {
            "name": "trace.json",
            "content": "local-bytes"
          },
          "steps": [
            {
              "id": "s3",
              "kind": "edit",
              "path": "docs/readme.md",
              "status": "error",
              "error": "nope"
            }
          ]
        }
      ],
      "metrics": [
        {
          "metric": "tests_passed",
          "unit": "count",
          "left": 3,
          "right": 7,
          "delta": 4,
          "delta_percent": 133.33333333333331,
          "supporting_event_ids": {
            "left": [],
            "right": []
          },
          "source": {
            "left": "native",
            "right": "job"
          },
          "coverage": {
            "left": 0.5,
            "right": 0.25
          },
          "supporting_counts": {
            "left": {
              "filtered": 0,
              "total": 3
            },
            "right": {
              "filtered": 0,
              "total": 1
            }
          }
        },
        {
          "metric": "duration",
          "left": 2,
          "right": 3,
          "delta": 1,
          "delta_percent": null,
          "supporting_event_ids": {
            "left": [],
            "right": [
              "s3"
            ]
          },
          "supporting_counts": {
            "left": {
              "filtered": 0,
              "total": 0
            },
            "right": {
              "filtered": 1,
              "total": 2
            }
          }
        }
      ],
      "flags": [
        {
          "code": "different_task",
          "severity": "mismatch",
          "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
        },
        "plain flag"
      ],
      "counts": {
        "left": {
          "filtered": 1,
          "total": 4
        },
        "right": {
          "filtered": 1,
          "total": 3
        }
      },
      "filters": {
        "action_types": [
          "edit"
        ],
        "file": null,
        "errors_only": false
      }
    }
  },
  {
    "kind": "filter",
    "name": "category via target",
    "criteria": {
      "action_types": [
        "test"
      ]
    },
    "expected": {
      "attempts": [
        {
          "identity": {
            "attempt_id": "run 1",
            "task_id": "task-9"
          },
          "source": "native_run",
          "events": [
            {
              "id": "e3",
              "type": "run",
              "target": "pytest tests/",
              "status": "failed",
              "error": "boom"
            }
          ]
        },
        {
          "identity": {
            "attempt_id": "job/7 x",
            "task_id": "task-9"
          },
          "source": "updraft_job",
          "attachment": {
            "name": "trace.json",
            "content": "local-bytes"
          },
          "steps": [
            {
              "id": "s2",
              "kind": "command",
              "target": "npm test",
              "status": "ok"
            }
          ]
        }
      ],
      "metrics": [
        {
          "metric": "tests_passed",
          "unit": "count",
          "left": 3,
          "right": 7,
          "delta": 4,
          "delta_percent": 133.33333333333331,
          "supporting_event_ids": {
            "left": [
              "e3"
            ],
            "right": [
              "s2"
            ]
          },
          "source": {
            "left": "native",
            "right": "job"
          },
          "coverage": {
            "left": 0.5,
            "right": 0.25
          },
          "supporting_counts": {
            "left": {
              "filtered": 1,
              "total": 3
            },
            "right": {
              "filtered": 1,
              "total": 1
            }
          }
        },
        {
          "metric": "duration",
          "left": 2,
          "right": 3,
          "delta": 1,
          "delta_percent": null,
          "supporting_event_ids": {
            "left": [],
            "right": []
          },
          "supporting_counts": {
            "left": {
              "filtered": 0,
              "total": 0
            },
            "right": {
              "filtered": 0,
              "total": 2
            }
          }
        }
      ],
      "flags": [
        {
          "code": "different_task",
          "severity": "mismatch",
          "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
        },
        "plain flag"
      ],
      "counts": {
        "left": {
          "filtered": 1,
          "total": 4
        },
        "right": {
          "filtered": 1,
          "total": 3
        }
      },
      "filters": {
        "action_types": [
          "test"
        ],
        "file": null,
        "errors_only": false
      }
    }
  },
  {
    "kind": "filter",
    "name": "file normalized",
    "criteria": {
      "file": "src\\app.ts"
    },
    "expected": {
      "attempts": [
        {
          "identity": {
            "attempt_id": "run 1",
            "task_id": "task-9"
          },
          "source": "native_run",
          "events": [
            {
              "id": "e1",
              "type": "read",
              "path": "src/app.ts",
              "status": "ok"
            },
            {
              "id": "e2",
              "type": "edit",
              "path": "./src/app.ts",
              "status": "ok"
            }
          ]
        },
        {
          "identity": {
            "attempt_id": "job/7 x",
            "task_id": "task-9"
          },
          "source": "updraft_job",
          "attachment": {
            "name": "trace.json",
            "content": "local-bytes"
          },
          "steps": [
            {
              "id": "s1",
              "kind": "read",
              "file": "src\\app.ts",
              "status": "ok"
            }
          ]
        }
      ],
      "metrics": [
        {
          "metric": "tests_passed",
          "unit": "count",
          "left": 3,
          "right": 7,
          "delta": 4,
          "delta_percent": 133.33333333333331,
          "supporting_event_ids": {
            "left": [
              "e1"
            ],
            "right": []
          },
          "source": {
            "left": "native",
            "right": "job"
          },
          "coverage": {
            "left": 0.5,
            "right": 0.25
          },
          "supporting_counts": {
            "left": {
              "filtered": 1,
              "total": 3
            },
            "right": {
              "filtered": 0,
              "total": 1
            }
          }
        },
        {
          "metric": "duration",
          "left": 2,
          "right": 3,
          "delta": 1,
          "delta_percent": null,
          "supporting_event_ids": {
            "left": [],
            "right": [
              "s1"
            ]
          },
          "supporting_counts": {
            "left": {
              "filtered": 0,
              "total": 0
            },
            "right": {
              "filtered": 1,
              "total": 2
            }
          }
        }
      ],
      "flags": [
        {
          "code": "different_task",
          "severity": "mismatch",
          "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
        },
        "plain flag"
      ],
      "counts": {
        "left": {
          "filtered": 2,
          "total": 4
        },
        "right": {
          "filtered": 1,
          "total": 3
        }
      },
      "filters": {
        "action_types": null,
        "file": "src/app.ts",
        "errors_only": false
      }
    }
  },
  {
    "kind": "filter",
    "name": "file no substring",
    "criteria": {
      "file": "src/app"
    },
    "expected": {
      "attempts": [
        {
          "identity": {
            "attempt_id": "run 1",
            "task_id": "task-9"
          },
          "source": "native_run",
          "events": []
        },
        {
          "identity": {
            "attempt_id": "job/7 x",
            "task_id": "task-9"
          },
          "source": "updraft_job",
          "attachment": {
            "name": "trace.json",
            "content": "local-bytes"
          },
          "steps": []
        }
      ],
      "metrics": [
        {
          "metric": "tests_passed",
          "unit": "count",
          "left": 3,
          "right": 7,
          "delta": 4,
          "delta_percent": 133.33333333333331,
          "supporting_event_ids": {
            "left": [],
            "right": []
          },
          "source": {
            "left": "native",
            "right": "job"
          },
          "coverage": {
            "left": 0.5,
            "right": 0.25
          },
          "supporting_counts": {
            "left": {
              "filtered": 0,
              "total": 3
            },
            "right": {
              "filtered": 0,
              "total": 1
            }
          }
        },
        {
          "metric": "duration",
          "left": 2,
          "right": 3,
          "delta": 1,
          "delta_percent": null,
          "supporting_event_ids": {
            "left": [],
            "right": []
          },
          "supporting_counts": {
            "left": {
              "filtered": 0,
              "total": 0
            },
            "right": {
              "filtered": 0,
              "total": 2
            }
          }
        }
      ],
      "flags": [
        {
          "code": "different_task",
          "severity": "mismatch",
          "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
        },
        "plain flag"
      ],
      "counts": {
        "left": {
          "filtered": 0,
          "total": 4
        },
        "right": {
          "filtered": 0,
          "total": 3
        }
      },
      "filters": {
        "action_types": null,
        "file": "src/app",
        "errors_only": false
      }
    }
  },
  {
    "kind": "filter",
    "name": "errors only",
    "criteria": {
      "errors_only": true
    },
    "expected": {
      "attempts": [
        {
          "identity": {
            "attempt_id": "run 1",
            "task_id": "task-9"
          },
          "source": "native_run",
          "events": [
            {
              "id": "e3",
              "type": "run",
              "target": "pytest tests/",
              "status": "failed",
              "error": "boom"
            }
          ]
        },
        {
          "identity": {
            "attempt_id": "job/7 x",
            "task_id": "task-9"
          },
          "source": "updraft_job",
          "attachment": {
            "name": "trace.json",
            "content": "local-bytes"
          },
          "steps": [
            {
              "id": "s3",
              "kind": "edit",
              "path": "docs/readme.md",
              "status": "error",
              "error": "nope"
            }
          ]
        }
      ],
      "metrics": [
        {
          "metric": "tests_passed",
          "unit": "count",
          "left": 3,
          "right": 7,
          "delta": 4,
          "delta_percent": 133.33333333333331,
          "supporting_event_ids": {
            "left": [
              "e3"
            ],
            "right": []
          },
          "source": {
            "left": "native",
            "right": "job"
          },
          "coverage": {
            "left": 0.5,
            "right": 0.25
          },
          "supporting_counts": {
            "left": {
              "filtered": 1,
              "total": 3
            },
            "right": {
              "filtered": 0,
              "total": 1
            }
          }
        },
        {
          "metric": "duration",
          "left": 2,
          "right": 3,
          "delta": 1,
          "delta_percent": null,
          "supporting_event_ids": {
            "left": [],
            "right": [
              "s3"
            ]
          },
          "supporting_counts": {
            "left": {
              "filtered": 0,
              "total": 0
            },
            "right": {
              "filtered": 1,
              "total": 2
            }
          }
        }
      ],
      "flags": [
        {
          "code": "different_task",
          "severity": "mismatch",
          "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
        },
        "plain flag"
      ],
      "counts": {
        "left": {
          "filtered": 1,
          "total": 4
        },
        "right": {
          "filtered": 1,
          "total": 3
        }
      },
      "filters": {
        "action_types": null,
        "file": null,
        "errors_only": true
      }
    }
  },
  {
    "kind": "filter",
    "name": "all criteria",
    "criteria": {
      "action_types": [
        "edit"
      ],
      "file": "docs/readme.md",
      "errors_only": true
    },
    "expected": {
      "attempts": [
        {
          "identity": {
            "attempt_id": "run 1",
            "task_id": "task-9"
          },
          "source": "native_run",
          "events": []
        },
        {
          "identity": {
            "attempt_id": "job/7 x",
            "task_id": "task-9"
          },
          "source": "updraft_job",
          "attachment": {
            "name": "trace.json",
            "content": "local-bytes"
          },
          "steps": [
            {
              "id": "s3",
              "kind": "edit",
              "path": "docs/readme.md",
              "status": "error",
              "error": "nope"
            }
          ]
        }
      ],
      "metrics": [
        {
          "metric": "tests_passed",
          "unit": "count",
          "left": 3,
          "right": 7,
          "delta": 4,
          "delta_percent": 133.33333333333331,
          "supporting_event_ids": {
            "left": [],
            "right": []
          },
          "source": {
            "left": "native",
            "right": "job"
          },
          "coverage": {
            "left": 0.5,
            "right": 0.25
          },
          "supporting_counts": {
            "left": {
              "filtered": 0,
              "total": 3
            },
            "right": {
              "filtered": 0,
              "total": 1
            }
          }
        },
        {
          "metric": "duration",
          "left": 2,
          "right": 3,
          "delta": 1,
          "delta_percent": null,
          "supporting_event_ids": {
            "left": [],
            "right": [
              "s3"
            ]
          },
          "supporting_counts": {
            "left": {
              "filtered": 0,
              "total": 0
            },
            "right": {
              "filtered": 1,
              "total": 2
            }
          }
        }
      ],
      "flags": [
        {
          "code": "different_task",
          "severity": "mismatch",
          "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
        },
        "plain flag"
      ],
      "counts": {
        "left": {
          "filtered": 0,
          "total": 4
        },
        "right": {
          "filtered": 1,
          "total": 3
        }
      },
      "filters": {
        "action_types": [
          "edit"
        ],
        "file": "docs/readme.md",
        "errors_only": true
      }
    }
  },
  {
    "kind": "filter",
    "name": "reset",
    "criteria": {},
    "expected": {
      "attempts": [
        {
          "identity": {
            "attempt_id": "run 1",
            "task_id": "task-9"
          },
          "source": "native_run",
          "events": [
            {
              "id": "e1",
              "type": "read",
              "path": "src/app.ts",
              "status": "ok"
            },
            {
              "id": "e2",
              "type": "edit",
              "path": "./src/app.ts",
              "status": "ok"
            },
            {
              "id": "e3",
              "type": "run",
              "target": "pytest tests/",
              "status": "failed",
              "error": "boom"
            },
            {
              "id": 7,
              "type": "read",
              "path": "docs/readme.md",
              "status": "ok"
            }
          ]
        },
        {
          "identity": {
            "attempt_id": "job/7 x",
            "task_id": "task-9"
          },
          "source": "updraft_job",
          "attachment": {
            "name": "trace.json",
            "content": "local-bytes"
          },
          "steps": [
            {
              "id": "s1",
              "kind": "read",
              "file": "src\\app.ts",
              "status": "ok"
            },
            {
              "id": "s2",
              "kind": "command",
              "target": "npm test",
              "status": "ok"
            },
            {
              "id": "s3",
              "kind": "edit",
              "path": "docs/readme.md",
              "status": "error",
              "error": "nope"
            }
          ]
        }
      ],
      "metrics": [
        {
          "metric": "tests_passed",
          "unit": "count",
          "left": 3,
          "right": 7,
          "delta": 4,
          "delta_percent": 133.33333333333331,
          "supporting_event_ids": {
            "left": [
              "e1",
              "e3",
              7
            ],
            "right": [
              "s2"
            ]
          },
          "source": {
            "left": "native",
            "right": "job"
          },
          "coverage": {
            "left": 0.5,
            "right": 0.25
          },
          "supporting_counts": {
            "left": {
              "filtered": 3,
              "total": 3
            },
            "right": {
              "filtered": 1,
              "total": 1
            }
          }
        },
        {
          "metric": "duration",
          "left": 2,
          "right": 3,
          "delta": 1,
          "delta_percent": null,
          "supporting_event_ids": {
            "left": [],
            "right": [
              "s1",
              "s3"
            ]
          },
          "supporting_counts": {
            "left": {
              "filtered": 0,
              "total": 0
            },
            "right": {
              "filtered": 2,
              "total": 2
            }
          }
        }
      ],
      "flags": [
        {
          "code": "different_task",
          "severity": "mismatch",
          "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
        },
        "plain flag"
      ],
      "counts": {
        "left": {
          "filtered": 4,
          "total": 4
        },
        "right": {
          "filtered": 3,
          "total": 3
        }
      },
      "filters": {
        "action_types": null,
        "file": null,
        "errors_only": false
      }
    }
  },
  {
    "kind": "swap",
    "expected": {
      "attempts": [
        {
          "identity": {
            "attempt_id": "job/7 x",
            "task_id": "task-9"
          },
          "source": "updraft_job",
          "attachment": {
            "name": "trace.json",
            "content": "local-bytes"
          },
          "steps": [
            {
              "id": "s1",
              "kind": "read",
              "file": "src\\app.ts",
              "status": "ok"
            },
            {
              "id": "s2",
              "kind": "command",
              "target": "npm test",
              "status": "ok"
            },
            {
              "id": "s3",
              "kind": "edit",
              "path": "docs/readme.md",
              "status": "error",
              "error": "nope"
            }
          ]
        },
        {
          "identity": {
            "attempt_id": "run 1",
            "task_id": "task-9"
          },
          "source": "native_run",
          "events": [
            {
              "id": "e1",
              "type": "read",
              "path": "src/app.ts",
              "status": "ok"
            },
            {
              "id": "e2",
              "type": "edit",
              "path": "./src/app.ts",
              "status": "ok"
            },
            {
              "id": "e3",
              "type": "run",
              "target": "pytest tests/",
              "status": "failed",
              "error": "boom"
            },
            {
              "id": 7,
              "type": "read",
              "path": "docs/readme.md",
              "status": "ok"
            }
          ]
        }
      ],
      "metrics": [
        {
          "metric": "tests_passed",
          "unit": "count",
          "left": 7,
          "right": 3,
          "delta": -4,
          "delta_percent": -57.14285714285714,
          "supporting_event_ids": {
            "left": [
              "s2"
            ],
            "right": [
              "e1",
              "e3",
              7
            ]
          },
          "source": {
            "left": "job",
            "right": "native"
          },
          "coverage": {
            "left": 0.25,
            "right": 0.5
          }
        },
        {
          "metric": "duration",
          "left": 3,
          "right": 2,
          "delta": -1,
          "delta_percent": -33.33333333333333,
          "supporting_event_ids": {
            "left": [
              "s1",
              "s3"
            ],
            "right": []
          }
        }
      ],
      "flags": [
        {
          "code": "different_task",
          "severity": "mismatch",
          "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
        },
        "plain flag"
      ]
    }
  },
  {
    "kind": "filter_swap",
    "name": "read then swap",
    "criteria": {
      "action_types": [
        "read"
      ]
    },
    "expected": {
      "attempts": [
        {
          "identity": {
            "attempt_id": "job/7 x",
            "task_id": "task-9"
          },
          "source": "updraft_job",
          "attachment": {
            "name": "trace.json",
            "content": "local-bytes"
          },
          "steps": [
            {
              "id": "s1",
              "kind": "read",
              "file": "src\\app.ts",
              "status": "ok"
            }
          ]
        },
        {
          "identity": {
            "attempt_id": "run 1",
            "task_id": "task-9"
          },
          "source": "native_run",
          "events": [
            {
              "id": "e1",
              "type": "read",
              "path": "src/app.ts",
              "status": "ok"
            },
            {
              "id": 7,
              "type": "read",
              "path": "docs/readme.md",
              "status": "ok"
            }
          ]
        }
      ],
      "metrics": [
        {
          "metric": "tests_passed",
          "unit": "count",
          "left": 7,
          "right": 3,
          "delta": -4,
          "delta_percent": -57.14285714285714,
          "supporting_event_ids": {
            "left": [],
            "right": [
              "e1",
              7
            ]
          },
          "source": {
            "left": "job",
            "right": "native"
          },
          "coverage": {
            "left": 0.25,
            "right": 0.5
          },
          "supporting_counts": {
            "left": {
              "filtered": 0,
              "total": 1
            },
            "right": {
              "filtered": 2,
              "total": 3
            }
          }
        },
        {
          "metric": "duration",
          "left": 3,
          "right": 2,
          "delta": -1,
          "delta_percent": -33.33333333333333,
          "supporting_event_ids": {
            "left": [
              "s1"
            ],
            "right": []
          },
          "supporting_counts": {
            "left": {
              "filtered": 1,
              "total": 2
            },
            "right": {
              "filtered": 0,
              "total": 0
            }
          }
        }
      ],
      "flags": [
        {
          "code": "different_task",
          "severity": "mismatch",
          "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
        },
        "plain flag"
      ],
      "counts": {
        "left": {
          "filtered": 1,
          "total": 3
        },
        "right": {
          "filtered": 2,
          "total": 4
        }
      },
      "filters": {
        "action_types": [
          "read"
        ],
        "file": null,
        "errors_only": false
      }
    }
  },
  {
    "kind": "share",
    "name": "stored attempts",
    "base_url": "https://app.example/compare?tab=trajectory",
    "expected": {
      "ok": true,
      "url": "https://app.example/compare?tab=trajectory&left_id=run+1&right_id=job%2F7+x&left_source=native_run&right_source=updraft_job",
      "requires_reattachment": true,
      "errors": []
    }
  },
  {
    "kind": "share",
    "name": "restricted side",
    "base_url": "https://app.example/compare?tab=trajectory",
    "document": {
      "attempts": [
        {
          "identity": {
            "attempt_id": "run 1",
            "task_id": "task-9"
          },
          "source": "native_run",
          "events": [
            {
              "id": "e1",
              "type": "read",
              "path": "src/app.ts",
              "status": "ok"
            },
            {
              "id": "e2",
              "type": "edit",
              "path": "./src/app.ts",
              "status": "ok"
            },
            {
              "id": "e3",
              "type": "run",
              "target": "pytest tests/",
              "status": "failed",
              "error": "boom"
            },
            {
              "id": 7,
              "type": "read",
              "path": "docs/readme.md",
              "status": "ok"
            }
          ],
          "accessible": false
        },
        {
          "identity": {
            "attempt_id": "job/7 x",
            "task_id": "task-9"
          },
          "source": "updraft_job",
          "attachment": {
            "name": "trace.json",
            "content": "local-bytes"
          },
          "steps": [
            {
              "id": "s1",
              "kind": "read",
              "file": "src\\app.ts",
              "status": "ok"
            },
            {
              "id": "s2",
              "kind": "command",
              "target": "npm test",
              "status": "ok"
            },
            {
              "id": "s3",
              "kind": "edit",
              "path": "docs/readme.md",
              "status": "error",
              "error": "nope"
            }
          ]
        }
      ],
      "metrics": [
        {
          "metric": "tests_passed",
          "unit": "count",
          "left": 3,
          "right": 7,
          "delta": 4,
          "delta_percent": 133.33333333333331,
          "supporting_event_ids": {
            "left": [
              "e1",
              "e3",
              7
            ],
            "right": [
              "s2"
            ]
          },
          "source": {
            "left": "native",
            "right": "job"
          },
          "coverage": {
            "left": 0.5,
            "right": 0.25
          }
        },
        {
          "metric": "duration",
          "left": 2,
          "right": 3,
          "delta": 1,
          "delta_percent": null,
          "supporting_event_ids": {
            "left": [],
            "right": [
              "s1",
              "s3"
            ]
          }
        }
      ],
      "flags": [
        {
          "code": "different_task",
          "severity": "mismatch",
          "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
        },
        "plain flag"
      ]
    },
    "expected": {
      "ok": false,
      "url": null,
      "requires_reattachment": true,
      "errors": [
        {
          "code": "trajectory_restricted",
          "message": "The left attempt is not available to you"
        }
      ]
    }
  },
  {
    "kind": "export_json",
    "name": "full document",
    "expected": "{\"attempts\": [{\"events\": [{\"id\": \"e1\", \"path\": \"src/app.ts\", \"status\": \"ok\", \"type\": \"read\"}, {\"id\": \"e2\", \"path\": \"./src/app.ts\", \"status\": \"ok\", \"type\": \"edit\"}, {\"error\": \"boom\", \"id\": \"e3\", \"status\": \"failed\", \"target\": \"pytest tests/\", \"type\": \"run\"}, {\"id\": 7, \"path\": \"docs/readme.md\", \"status\": \"ok\", \"type\": \"read\"}], \"identity\": {\"attempt_id\": \"run 1\", \"task_id\": \"task-9\"}, \"source\": \"native_run\"}, {\"attachment\": {\"content\": \"local-bytes\", \"name\": \"trace.json\"}, \"identity\": {\"attempt_id\": \"job/7 x\", \"task_id\": \"task-9\"}, \"source\": \"updraft_job\", \"steps\": [{\"file\": \"src\\\\app.ts\", \"id\": \"s1\", \"kind\": \"read\", \"status\": \"ok\"}, {\"id\": \"s2\", \"kind\": \"command\", \"status\": \"ok\", \"target\": \"npm test\"}, {\"error\": \"nope\", \"id\": \"s3\", \"kind\": \"edit\", \"path\": \"docs/readme.md\", \"status\": \"error\"}]}], \"flags\": [{\"code\": \"different_task\", \"message\": \"The attempts differ <b>bold</b> https://example.example/x src=y\", \"severity\": \"mismatch\"}, \"plain flag\"], \"metrics\": [{\"coverage\": {\"left\": 0.5, \"right\": 0.25}, \"delta\": 4, \"delta_percent\": 133.33333333333331, \"left\": 3, \"metric\": \"tests_passed\", \"right\": 7, \"source\": {\"left\": \"native\", \"right\": \"job\"}, \"supporting_event_ids\": {\"left\": [\"e1\", \"e3\", 7], \"right\": [\"s2\"]}, \"unit\": \"count\"}, {\"delta\": 1, \"delta_percent\": null, \"left\": 2, \"metric\": \"duration\", \"right\": 3, \"supporting_event_ids\": {\"left\": [], \"right\": [\"s1\", \"s3\"]}}]}"
  },
  {
    "kind": "export_json",
    "name": "filtered document",
    "document": {
      "attempts": [
        {
          "identity": {
            "attempt_id": "run 1",
            "task_id": "task-9"
          },
          "source": "native_run",
          "events": [
            {
              "id": "e1",
              "type": "read",
              "path": "src/app.ts",
              "status": "ok"
            },
            {
              "id": 7,
              "type": "read",
              "path": "docs/readme.md",
              "status": "ok"
            }
          ]
        },
        {
          "identity": {
            "attempt_id": "job/7 x",
            "task_id": "task-9"
          },
          "source": "updraft_job",
          "attachment": {
            "name": "trace.json",
            "content": "local-bytes"
          },
          "steps": [
            {
              "id": "s1",
              "kind": "read",
              "file": "src\\app.ts",
              "status": "ok"
            }
          ]
        }
      ],
      "metrics": [
        {
          "metric": "tests_passed",
          "unit": "count",
          "left": 3,
          "right": 7,
          "delta": 4,
          "delta_percent": 133.33333333333331,
          "supporting_event_ids": {
            "left": [
              "e1",
              7
            ],
            "right": []
          },
          "source": {
            "left": "native",
            "right": "job"
          },
          "coverage": {
            "left": 0.5,
            "right": 0.25
          },
          "supporting_counts": {
            "left": {
              "filtered": 2,
              "total": 3
            },
            "right": {
              "filtered": 0,
              "total": 1
            }
          }
        },
        {
          "metric": "duration",
          "left": 2,
          "right": 3,
          "delta": 1,
          "delta_percent": null,
          "supporting_event_ids": {
            "left": [],
            "right": [
              "s1"
            ]
          },
          "supporting_counts": {
            "left": {
              "filtered": 0,
              "total": 0
            },
            "right": {
              "filtered": 1,
              "total": 2
            }
          }
        }
      ],
      "flags": [
        {
          "code": "different_task",
          "severity": "mismatch",
          "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
        },
        "plain flag"
      ],
      "counts": {
        "left": {
          "filtered": 2,
          "total": 4
        },
        "right": {
          "filtered": 1,
          "total": 3
        }
      },
      "filters": {
        "action_types": [
          "read"
        ],
        "file": null,
        "errors_only": false
      }
    },
    "expected": "{\"attempts\": [{\"events\": [{\"id\": \"e1\", \"path\": \"src/app.ts\", \"status\": \"ok\", \"type\": \"read\"}, {\"id\": 7, \"path\": \"docs/readme.md\", \"status\": \"ok\", \"type\": \"read\"}], \"identity\": {\"attempt_id\": \"run 1\", \"task_id\": \"task-9\"}, \"source\": \"native_run\"}, {\"attachment\": {\"content\": \"local-bytes\", \"name\": \"trace.json\"}, \"identity\": {\"attempt_id\": \"job/7 x\", \"task_id\": \"task-9\"}, \"source\": \"updraft_job\", \"steps\": [{\"file\": \"src\\\\app.ts\", \"id\": \"s1\", \"kind\": \"read\", \"status\": \"ok\"}]}], \"counts\": {\"left\": {\"filtered\": 2, \"total\": 4}, \"right\": {\"filtered\": 1, \"total\": 3}}, \"filters\": {\"action_types\": [\"read\"], \"errors_only\": false, \"file\": null}, \"flags\": [{\"code\": \"different_task\", \"message\": \"The attempts differ <b>bold</b> https://example.example/x src=y\", \"severity\": \"mismatch\"}, \"plain flag\"], \"metrics\": [{\"coverage\": {\"left\": 0.5, \"right\": 0.25}, \"delta\": 4, \"delta_percent\": 133.33333333333331, \"left\": 3, \"metric\": \"tests_passed\", \"right\": 7, \"source\": {\"left\": \"native\", \"right\": \"job\"}, \"supporting_counts\": {\"left\": {\"filtered\": 2, \"total\": 3}, \"right\": {\"filtered\": 0, \"total\": 1}}, \"supporting_event_ids\": {\"left\": [\"e1\", 7], \"right\": []}, \"unit\": \"count\"}, {\"delta\": 1, \"delta_percent\": null, \"left\": 2, \"metric\": \"duration\", \"right\": 3, \"supporting_counts\": {\"left\": {\"filtered\": 0, \"total\": 0}, \"right\": {\"filtered\": 1, \"total\": 2}}, \"supporting_event_ids\": {\"left\": [], \"right\": [\"s1\"]}}]}"
  },
  {
    "kind": "export_html",
    "name": "full document",
    "expected": "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n<title>Trajectory comparison</title>\n<style>body { font-family: system-ui, sans-serif; margin: 2rem; color: #1f2933; }\nh1 { font-size: 1.35rem; }\nh2 { font-size: 1.05rem; margin: 1.25rem 0 0.5rem; }\nh3 { font-size: 0.95rem; margin: 0.75rem 0 0.25rem; }\ntable { border-collapse: collapse; margin: 0.5rem 0 1rem; }\nth, td { border: 1px solid #cbd2d9; padding: 0.25rem 0.5rem; text-align: left;\n       vertical-align: top; font-size: 0.875rem; }\nth { background: #f5f7fa; }\n.lanes { display: flex; gap: 1.5rem; flex-wrap: wrap; }\n.lane { flex: 1 1 22rem; }\n.muted { color: #616e7c; }\n</style>\n</head>\n<body>\n<h1>Trajectory comparison</h1>\n<h2>Flags</h2>\n<ul>\n<li><strong>different_task</strong> (mismatch): The attempts differ &lt;b&gt;bold&lt;/b&gt; https&#58;//example.example/x src&#61;y</li>\n<li>plain flag</li>\n</ul>\n<div class=\"lanes\">\n<section class=\"lane\">\n<h2>Left attempt</h2>\n<table><tr><td>attempt_id</td><td>run 1</td></tr><tr><td>task_id</td><td>task-9</td></tr><tr><td>source</td><td>native_run</td></tr></table>\n<h3>Events</h3>\n<table><tr><th>id</th><th>type</th><th>path</th><th>target</th><th>status</th><th>error</th></tr>\n<tr><td>e1</td><td>read</td><td>src/app.ts</td><td></td><td>ok</td><td></td></tr>\n<tr><td>e2</td><td>edit</td><td>./src/app.ts</td><td></td><td>ok</td><td></td></tr>\n<tr><td>e3</td><td>run</td><td></td><td>pytest tests/</td><td>failed</td><td>boom</td></tr>\n<tr><td>7</td><td>read</td><td>docs/readme.md</td><td></td><td>ok</td><td></td></tr>\n</table>\n</section>\n<section class=\"lane\">\n<h2>Right attempt</h2>\n<table><tr><td>attempt_id</td><td>job/7 x</td></tr><tr><td>task_id</td><td>task-9</td></tr><tr><td>source</td><td>updraft_job</td></tr></table>\n<h3>Steps</h3>\n<table><tr><th>id</th><th>type</th><th>path</th><th>target</th><th>status</th><th>error</th></tr>\n<tr><td>s1</td><td>read</td><td>src\\app.ts</td><td></td><td>ok</td><td></td></tr>\n<tr><td>s2</td><td>command</td><td></td><td>npm test</td><td>ok</td><td></td></tr>\n<tr><td>s3</td><td>edit</td><td>docs/readme.md</td><td></td><td>error</td><td>nope</td></tr>\n</table>\n</section>\n</div>\n<h2>Metrics</h2>\n<table><tr><th>Metric</th><th>Left</th><th>Right</th><th>Delta</th><th>Delta %</th></tr>\n<tr><td>tests_passed (count)</td><td>3</td><td>7</td><td>4</td><td>133.33333333333331</td></tr>\n<tr><td>duration</td><td>2</td><td>3</td><td>1</td><td>unavailable</td></tr>\n</table>\n</body>\n</html>\n"
  },
  {
    "kind": "export_html",
    "name": "filtered document",
    "document": {
      "attempts": [
        {
          "identity": {
            "attempt_id": "run 1",
            "task_id": "task-9"
          },
          "source": "native_run",
          "events": [
            {
              "id": "e1",
              "type": "read",
              "path": "src/app.ts",
              "status": "ok"
            },
            {
              "id": 7,
              "type": "read",
              "path": "docs/readme.md",
              "status": "ok"
            }
          ]
        },
        {
          "identity": {
            "attempt_id": "job/7 x",
            "task_id": "task-9"
          },
          "source": "updraft_job",
          "attachment": {
            "name": "trace.json",
            "content": "local-bytes"
          },
          "steps": [
            {
              "id": "s1",
              "kind": "read",
              "file": "src\\app.ts",
              "status": "ok"
            }
          ]
        }
      ],
      "metrics": [
        {
          "metric": "tests_passed",
          "unit": "count",
          "left": 3,
          "right": 7,
          "delta": 4,
          "delta_percent": 133.33333333333331,
          "supporting_event_ids": {
            "left": [
              "e1",
              7
            ],
            "right": []
          },
          "source": {
            "left": "native",
            "right": "job"
          },
          "coverage": {
            "left": 0.5,
            "right": 0.25
          },
          "supporting_counts": {
            "left": {
              "filtered": 2,
              "total": 3
            },
            "right": {
              "filtered": 0,
              "total": 1
            }
          }
        },
        {
          "metric": "duration",
          "left": 2,
          "right": 3,
          "delta": 1,
          "delta_percent": null,
          "supporting_event_ids": {
            "left": [],
            "right": [
              "s1"
            ]
          },
          "supporting_counts": {
            "left": {
              "filtered": 0,
              "total": 0
            },
            "right": {
              "filtered": 1,
              "total": 2
            }
          }
        }
      ],
      "flags": [
        {
          "code": "different_task",
          "severity": "mismatch",
          "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
        },
        "plain flag"
      ],
      "counts": {
        "left": {
          "filtered": 2,
          "total": 4
        },
        "right": {
          "filtered": 1,
          "total": 3
        }
      },
      "filters": {
        "action_types": [
          "read"
        ],
        "file": null,
        "errors_only": false
      }
    },
    "expected": "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n<title>Trajectory comparison</title>\n<style>body { font-family: system-ui, sans-serif; margin: 2rem; color: #1f2933; }\nh1 { font-size: 1.35rem; }\nh2 { font-size: 1.05rem; margin: 1.25rem 0 0.5rem; }\nh3 { font-size: 0.95rem; margin: 0.75rem 0 0.25rem; }\ntable { border-collapse: collapse; margin: 0.5rem 0 1rem; }\nth, td { border: 1px solid #cbd2d9; padding: 0.25rem 0.5rem; text-align: left;\n       vertical-align: top; font-size: 0.875rem; }\nth { background: #f5f7fa; }\n.lanes { display: flex; gap: 1.5rem; flex-wrap: wrap; }\n.lane { flex: 1 1 22rem; }\n.muted { color: #616e7c; }\n</style>\n</head>\n<body>\n<h1>Trajectory comparison</h1>\n<h2>Flags</h2>\n<ul>\n<li><strong>different_task</strong> (mismatch): The attempts differ &lt;b&gt;bold&lt;/b&gt; https&#58;//example.example/x src&#61;y</li>\n<li>plain flag</li>\n</ul>\n<div class=\"lanes\">\n<section class=\"lane\">\n<h2>Left attempt</h2>\n<p class=\"muted\">Showing 2 of 4 events after filtering.</p>\n<table><tr><td>attempt_id</td><td>run 1</td></tr><tr><td>task_id</td><td>task-9</td></tr><tr><td>source</td><td>native_run</td></tr></table>\n<h3>Events</h3>\n<table><tr><th>id</th><th>type</th><th>path</th><th>target</th><th>status</th><th>error</th></tr>\n<tr><td>e1</td><td>read</td><td>src/app.ts</td><td></td><td>ok</td><td></td></tr>\n<tr><td>7</td><td>read</td><td>docs/readme.md</td><td></td><td>ok</td><td></td></tr>\n</table>\n</section>\n<section class=\"lane\">\n<h2>Right attempt</h2>\n<p class=\"muted\">Showing 1 of 3 events after filtering.</p>\n<table><tr><td>attempt_id</td><td>job/7 x</td></tr><tr><td>task_id</td><td>task-9</td></tr><tr><td>source</td><td>updraft_job</td></tr></table>\n<h3>Steps</h3>\n<table><tr><th>id</th><th>type</th><th>path</th><th>target</th><th>status</th><th>error</th></tr>\n<tr><td>s1</td><td>read</td><td>src\\app.ts</td><td></td><td>ok</td><td></td></tr>\n</table>\n</section>\n</div>\n<h2>Metrics</h2>\n<table><tr><th>Metric</th><th>Left</th><th>Right</th><th>Delta</th><th>Delta %</th></tr>\n<tr><td>tests_passed (count)</td><td>3</td><td>7</td><td>4</td><td>133.33333333333331</td></tr>\n<tr><td>duration</td><td>2</td><td>3</td><td>1</td><td>unavailable</td></tr>\n</table>\n</body>\n</html>\n"
  },
  {
    "kind": "cli",
    "name": "filter then swap",
    "payload": {
      "comparison": {
        "attempts": [
          {
            "identity": {
              "attempt_id": "run 1",
              "task_id": "task-9"
            },
            "source": "native_run",
            "events": [
              {
                "id": "e1",
                "type": "read",
                "path": "src/app.ts",
                "status": "ok"
              },
              {
                "id": "e2",
                "type": "edit",
                "path": "./src/app.ts",
                "status": "ok"
              },
              {
                "id": "e3",
                "type": "run",
                "target": "pytest tests/",
                "status": "failed",
                "error": "boom"
              },
              {
                "id": 7,
                "type": "read",
                "path": "docs/readme.md",
                "status": "ok"
              }
            ]
          },
          {
            "identity": {
              "attempt_id": "job/7 x",
              "task_id": "task-9"
            },
            "source": "updraft_job",
            "attachment": {
              "name": "trace.json",
              "content": "local-bytes"
            },
            "steps": [
              {
                "id": "s1",
                "kind": "read",
                "file": "src\\app.ts",
                "status": "ok"
              },
              {
                "id": "s2",
                "kind": "command",
                "target": "npm test",
                "status": "ok"
              },
              {
                "id": "s3",
                "kind": "edit",
                "path": "docs/readme.md",
                "status": "error",
                "error": "nope"
              }
            ]
          }
        ],
        "metrics": [
          {
            "metric": "tests_passed",
            "unit": "count",
            "left": 3,
            "right": 7,
            "delta": 4,
            "delta_percent": 133.33333333333331,
            "supporting_event_ids": {
              "left": [
                "e1",
                "e3",
                7
              ],
              "right": [
                "s2"
              ]
            },
            "source": {
              "left": "native",
              "right": "job"
            },
            "coverage": {
              "left": 0.5,
              "right": 0.25
            }
          },
          {
            "metric": "duration",
            "left": 2,
            "right": 3,
            "delta": 1,
            "delta_percent": null,
            "supporting_event_ids": {
              "left": [],
              "right": [
                "s1",
                "s3"
              ]
            }
          }
        ],
        "flags": [
          {
            "code": "different_task",
            "severity": "mismatch",
            "message": "The attempts differ <b>bold</b> https://example.example/x src=y"
          },
          "plain flag"
        ]
      },
      "filters": {
        "action_types": [
          "read"
        ],
        "errors_only": false
      },
      "swap": true
    },
    "rc": 0,
    "stderr": "",
    "expected": "{\"attempts\": [{\"attachment\": {\"content\": \"local-bytes\", \"name\": \"trace.json\"}, \"identity\": {\"attempt_id\": \"job/7 x\", \"task_id\": \"task-9\"}, \"source\": \"updraft_job\", \"steps\": [{\"file\": \"src\\\\app.ts\", \"id\": \"s1\", \"kind\": \"read\", \"status\": \"ok\"}]}, {\"events\": [{\"id\": \"e1\", \"path\": \"src/app.ts\", \"status\": \"ok\", \"type\": \"read\"}, {\"id\": 7, \"path\": \"docs/readme.md\", \"status\": \"ok\", \"type\": \"read\"}], \"identity\": {\"attempt_id\": \"run 1\", \"task_id\": \"task-9\"}, \"source\": \"native_run\"}], \"counts\": {\"left\": {\"filtered\": 1, \"total\": 3}, \"right\": {\"filtered\": 2, \"total\": 4}}, \"filters\": {\"action_types\": [\"read\"], \"errors_only\": false, \"file\": null}, \"flags\": [{\"code\": \"different_task\", \"message\": \"The attempts differ <b>bold</b> https://example.example/x src=y\", \"severity\": \"mismatch\"}, \"plain flag\"], \"metrics\": [{\"coverage\": {\"left\": 0.25, \"right\": 0.5}, \"delta\": -4, \"delta_percent\": -57.14285714285714, \"left\": 7, \"metric\": \"tests_passed\", \"right\": 3, \"source\": {\"left\": \"job\", \"right\": \"native\"}, \"supporting_counts\": {\"left\": {\"filtered\": 0, \"total\": 1}, \"right\": {\"filtered\": 2, \"total\": 3}}, \"supporting_event_ids\": {\"left\": [], \"right\": [\"e1\", 7]}, \"unit\": \"count\"}, {\"delta\": -1, \"delta_percent\": -33.33333333333333, \"left\": 3, \"metric\": \"duration\", \"right\": 2, \"supporting_counts\": {\"left\": {\"filtered\": 1, \"total\": 2}, \"right\": {\"filtered\": 0, \"total\": 0}}, \"supporting_event_ids\": {\"left\": [\"s1\"], \"right\": []}}]}\n"
  }
]
